"""
Stage 11.3: removing a member from a company. In LEO, Remove on a member card is a guided handover
of deals, phone line and reports, and access ends at the last step (specification). This
backend's removal flow follows four steps ("What they hold", "Move the work", "Their line",
"Confirm"); those step names come from the project brief, not from the specifications.

Phase 1 is the read side: what a member holds, the choices the handover will offer, and a
version of that state. Phase 2 adds ``remove_member``, the confirming step, revoking the member's
sent invitations; Phase 3 adds the other handover, the removing Admin taking them over.

This app sits above ``access``, ``teams`` and ``invitations`` and nothing imports it. Removal
needs services from all three, and ``invitations`` already imports ``access``.

What a member can hold in the backend today:
  * team links;
  * job roles (active or not);
  * stored permission overrides;
  * pending invitations they sent;
  * being the company's default Dispo and / or default TC (D2.2c-3 H5, ``handoff_defaults``:
    ``["dispo"]``, ``["tc"]``, ``["dispo", "tc"]`` or ``[]``). Removal clears them.

Deals, phone lines and report credit do not exist yet (``NOT_YET_SUPPORTED``). The preview shows
them as ``null``, meaning "not tracked", which is different from "holds none".

The removal version
-------------------
A SHA-256 over a canonical JSON object (sorted keys, no whitespace, ASCII, lists sorted). The
object holds everything that changes what removal does or what the handover offers:
  * the member: company, membership id, status, access level;
  * each team link: team id, and whether this member is the team's only person (removing them
    would leave it empty);
  * each held job role, by id;
  * each stored override: code, effect, value;
  * each pending, unexpired invitation they sent: id, email, access level, stored permissions,
    job role ids, expiry. A resend changes the expiry and the inviter, so it is seen. A revoke,
    an acceptance or expiry drops the invitation from the set;
  * the hand-off defaults naming this member (H5; scheme ``removal-v2``). Setting or clearing a
    default takes the company row first too (``apps.deal_settings.handoff``).

Every writer of that state takes the company row lock first (access services, job roles, teams,
invitations), so under that lock the version is stable. The confirming request (Phase 2)
recomputes it there and refuses a stale plan.

Deliberately NOT in the version:
  * display labels (team and job role names; the member's name and email): renaming changes
    nothing removal does;
  * whether the member's account is active: removal is allowed either way (decision D6), and an
    account is deactivated without the company lock;
  * whether a held job role is active: held roles are kept on removal either way (D4);
  * whether a stored override's permission is retired: a catalog sync runs without the company
    lock, and overrides are kept on removal either way (D4);
  * an invitation's ``email_sent_at``, ``updated_at`` and link digests: an invitee asking for the
    emailed link rewrites these without changing the handover, and token material is never fed
    into a value the client sees.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import MembershipPermission
from apps.access.services import set_membership_status
from apps.accounts.models import Company, CompanyMembership, MembershipJobRole
from apps.common.retry import retry_on_deadlock
from apps.deal_settings import handoff as handoff_defaults
from apps.invitations.models import Invitation, InvitationJobRole
from apps.invitations.services import resend_invitation, revoke_invitation
from apps.teams.models import Team, TeamMembership

VERSION_SCHEME = "removal-v2"  # v2 (D2.2c-3 H5): + handoff_defaults
NOT_YET_SUPPORTED = ("deals", "phone_lines", "report_credit")
SENT_INVITATION_OPTIONS = ("revoke", "take_over")  # D3


def removable_member(company_id, membership_id):
    """
    The member a removal may target, or None: an ACTIVE membership of this company, whatever the
    state of its account (D6: removing a disabled account is the clean-up path). Pending, removed,
    unknown and other-company memberships all look alike.
    """
    return (
        CompanyMembership.objects.select_related("user")
        .filter(pk=membership_id, company_id=company_id, status=CompanyMembership.Status.ACTIVE)
        .first()
    )


def holdings(target, *, now=None):
    """
    What ``target`` holds in its company, as plain data. A fixed number of queries, whatever the
    size: five (teams, job roles, overrides, invitations, hand-off defaults), plus one for the
    invitations' job roles when there are pending invitations.
    ``now`` decides which invitations are still pending (default: the current time).
    """
    now = now or timezone.now()
    company_id = target.company_id

    linked = TeamMembership.objects.filter(company_id=company_id, membership_id=target.pk)
    teams = [
        {"id": team.pk, "name": team.name, "would_be_left_empty": team.people == 1}
        for team in Team.objects.filter(company_id=company_id, pk__in=linked.values("team_id"))
        .annotate(people=Count("member_links"))
        .order_by("name", "pk")
    ]

    job_roles = [
        {"id": row["job_role_id"], "name": row["job_role__name"], "slug": row["job_role__slug"],
         "is_active": row["job_role__is_active"]}
        for row in MembershipJobRole.objects.filter(company_id=company_id, membership_id=target.pk)
        .order_by("job_role__name", "job_role_id")
        .values("job_role_id", "job_role__name", "job_role__slug", "job_role__is_active")
    ]

    overrides = [
        {"code": code, "effect": effect, "value": value, "retired": not is_active}
        for code, is_active, effect, value in MembershipPermission.objects.filter(
            company_id=company_id, membership_id=target.pk
        )
        .order_by("permission__code")
        .values_list("permission__code", "permission__is_active", "effect", "value")
    ]

    invitations = list(
        Invitation.objects.filter(
            company_id=company_id, invited_by_id=target.pk,
            state=Invitation.State.PENDING, expires_at__gt=now,
        )
        .order_by("created_at", "pk")
        .values("id", "email", "access_level", "permissions", "expires_at")
    )
    roles_of = {row["id"]: [] for row in invitations}
    if roles_of:
        for invitation_id, job_role_id in InvitationJobRole.objects.filter(
            company_id=company_id, invitation_id__in=roles_of
        ).values_list("invitation_id", "job_role_id"):
            roles_of[invitation_id].append(job_role_id)
    for row in invitations:
        row["job_role_ids"] = sorted(roles_of[row["id"]], key=str)

    return {
        "teams": teams, "job_roles": job_roles, "overrides": overrides, "sent_invitations": invitations,
        "handoff_defaults": handoff_defaults.roles_held_by(company_id, target.pk),
    }


def _canonical(value):
    """JSON text for hashing: sorted keys, no whitespace, ASCII only."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _instant(value):
    return value.astimezone(UTC).isoformat()


def removal_version(target, held):
    """The removal version of ``target`` with ``held`` (from ``holdings``). See the module notes."""
    state = {
        "scheme": VERSION_SCHEME,
        "company": str(target.company_id),
        "membership": str(target.pk),
        "status": target.status,
        "access_level": target.access_level,
        "teams": sorted([str(t["id"]), t["would_be_left_empty"]] for t in held["teams"]),
        "job_roles": sorted(str(r["id"]) for r in held["job_roles"]),
        "overrides": sorted([o["code"], o["effect"], o["value"]] for o in held["overrides"]),
        "sent_invitations": sorted(
            [
                str(i["id"]), i["email"], i["access_level"],
                sorted(_canonical(p) for p in (i["permissions"] or [])),
                [str(r) for r in i["job_role_ids"]],
                _instant(i["expires_at"]),
            ]
            for i in held["sent_invitations"]
        ),
        "handoff_defaults": sorted(held["handoff_defaults"]),
    }
    return hashlib.sha256(_canonical(state).encode("ascii")).hexdigest()


def blockers(actor_membership, target):
    """
    Reasons the removal would be refused, for the preview, read without locks.

    ``last_admin`` is deliberately absent. Only an Admin may remove (D2) and nobody may remove
    themselves, so an authorised caller is always an active Admin other than the target, and the
    target is never the last Admin. The service refuses it anyway, under the lock.
    """
    return ["cannot_edit_self"] if actor_membership.pk == target.pk else []


def removal_preview(actor_membership, target, *, now=None):
    """Everything ``GET .../members/{id}/removal/`` returns, for ``actor_membership`` (an Admin)."""
    held = holdings(target, now=now)
    return {
        "member": target,
        "blockers": blockers(actor_membership, target),
        "holdings": {**held, **{name: None for name in NOT_YET_SUPPORTED}},
        "not_yet_supported": list(NOT_YET_SUPPORTED),
        "handover_options": {"sent_invitations": list(SENT_INVITATION_OPTIONS)},
        "version": removal_version(target, held),
    }


# --- confirming a removal (Phase 2) ---------------------------------------------------------------


@dataclass(frozen=True)
class RemovalResult:
    """What a removal did. Ids only: never a token or a link."""

    membership_id: object
    teams_left: tuple = field(default_factory=tuple)
    invitations_revoked: tuple = field(default_factory=tuple)
    invitations_taken_over: tuple = field(default_factory=tuple)
    handoff_defaults_cleared: tuple = field(default_factory=tuple)


def _member_not_found():
    return AccessValidationError("member_not_found", "No such member.")


def _take_over(actor, company_id, invitation_id):
    """
    ``actor`` becomes the inviter, through ``resend_invitation``, unchanged: their authority is
    rehearsed against the stored level and permissions, both links are replaced, the expiry
    restarts, and the new emailed link is sent after commit (discarded if this transaction rolls
    back). The copy token it returns is dropped here: never stored, logged or returned (T2).
    """
    resend_invitation(actor, company_id, invitation_id)


@retry_on_deadlock
def remove_member(actor, company_id, membership_id, *, expected_version, sent_invitations="revoke"):
    """
    Remove an ACTIVE member of ``company_id`` (Stage 11.3, the wizard's "Confirm"), as previewed.
    ``expected_version`` is the preview's ``version``; ``sent_invitations`` is ``"revoke"`` or
    ``"take_over"`` (D3). All or nothing, in ONE transaction:

      1. the target must be removable (``removable_member``), else ``member_not_found``;
      2. the company row is locked (``FOR NO KEY UPDATE``): every writer of what a member holds
         takes it first, so from here on nothing that matters can change. A suspended company is
         refused here (``company_suspended``), whatever the target holds and whoever acts
         (``Actor.system()`` included). The status is read from the locked row, so a suspension
         that committed while this waited is seen;
      3. the target is read again under the lock (a removal committed meanwhile gives 404);
      4. a fresh ``now``, the holdings and their version, read BEFORE anything is written;
      5. ``set_membership_status(actor, target, "removed")``, unchanged. It authorises under the
         same lock (Admin only, never yourself, the last Admin stays, an inactive actor is
         refused), takes the member off their teams (TeamChangeLog) and writes the
         AccessChangeLog ``status`` entry. Job roles and overrides are kept;
      6. only now is the version compared (O1: an authorisation failure is reported before a
         stale plan): a difference is ``stale_removal_plan``, and the transaction rolls back,
         step 5 included;
      7. the hand-off defaults naming the target are cleared (H5; ``handoff_defaults.clear_member``,
         this company's row only), as the snapshot of step 4 showed them: nothing else can change
         them while the company row is held;
      8. every invitation in the snapshot of step 4 (pending and unexpired at that moment, and no
         other) is handed over, as ``actor``. Invitations that expired earlier are left as they
         are (O6); none expired after step 4 is added:
           * ``revoke``: ``revoke_invitation``; both links die;
           * ``take_over``: ``resend_invitation`` (``_take_over``); ``actor`` becomes the
             inviter, the old links die, the expiry restarts at the full lifetime, and the new
             emailed links are sent after commit. An invitation ``actor`` could not have sent
             (a stored permission since retired or unknown) fails the WHOLE removal with the
             rehearsal's code; nothing is revoked instead (T4). The previous inviter is kept
             nowhere: there is no invitation history table (D8, T7).

    Both invitation services lock the company row and the acting membership again, both
    already held by this transaction, and then the invitation, so the lock order stays
    company-first. Their deadlock retry does nothing here (the caller owns the transaction);
    this function's retry runs the whole removal again from step 1. Any failure rolls back
    everything, earlier invitations included, and Django discards the emails queued with
    ``on_commit`` by a transaction that rolls back.

    Actors: a suspended company is refused first, for every actor. Otherwise a non-API actor
    such as ``Actor.system()`` can remove a member who sent no pending invitations, but when
    there are some, the invitation services refuse it (403 ``not_authorized``) and the whole
    removal rolls back. The Django admin does not call this function: it removes through
    ``set_membership_status`` alone (O3), which neither checks suspension nor hands over
    invitations, so an operator can still remove members of a suspended company.
    """
    if sent_invitations not in SENT_INVITATION_OPTIONS:
        raise AccessValidationError("invalid_handover", "sent_invitations must be revoke or take_over.")
    with transaction.atomic():
        if removable_member(company_id, membership_id) is None:
            raise _member_not_found()
        company = Company.objects.select_for_update(no_key=True).get(pk=company_id)
        if company.status == Company.Status.SUSPENDED:
            raise AccessDenied("company_suspended", "This company is suspended.")
        target = removable_member(company_id, membership_id)
        if target is None:
            raise _member_not_found()

        held = holdings(target, now=timezone.now())
        current = removal_version(target, held)

        set_membership_status(actor, target, CompanyMembership.Status.REMOVED)
        if current != expected_version:
            raise AccessValidationError(
                "stale_removal_plan",
                "What this member holds changed since the preview. Review it again.",
            )

        cleared = handoff_defaults.clear_member(company_id, target.pk, held["handoff_defaults"])

        hand_over = revoke_invitation if sent_invitations == "revoke" else _take_over
        handed = []
        for invitation in held["sent_invitations"]:
            hand_over(actor, company_id, invitation["id"])
            handed.append(invitation["id"])

    return RemovalResult(
        membership_id=target.pk,
        teams_left=tuple(team["id"] for team in held["teams"]),
        invitations_revoked=tuple(handed) if sent_invitations == "revoke" else (),
        invitations_taken_over=tuple(handed) if sent_invitations == "take_over" else (),
        handoff_defaults_cleared=tuple(cleared),
    )
