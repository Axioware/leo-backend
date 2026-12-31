"""
Stage 11.3, Phase 2: confirming a removal.

    POST /api/v1/companies/{c}/members/{m}/removal/   {"expected_version": ..., "sent_invitations": "revoke"}

Admins only. One transaction: the member's status becomes removed (existing service: team links
dropped, audit entry), the pending invitations they sent are revoked, and the version previewed
must still be the version of what they hold. Anything else: nothing changes.
"""

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import OverrideSpec, change_access_level, set_membership_status, set_permission_override
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, CompanyMembership, JobRole, MembershipJobRole, User
from apps.accounts.services import assign_job_role
from apps.invitations.models import Invitation
from apps.invitations.services import create_invitation, resend_invitation, revoke_invitation
from apps.members import removal
from apps.teams.models import Team, TeamChangeLog, TeamMembership
from apps.teams.services import add_member, create_team, remove_member

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
HEX = "0123456789abcdef" * 4


def url(company, membership):
    return reverse(
        "member-removal",
        kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)},
    )


def target_of(s, target):
    return s[target] if isinstance(target, str) else target


def version(s, target, who="admin"):
    r = jwt_client(s[who].user).get(url(s["c1"], target_of(s, target)))
    assert r.status_code == 200, r.content
    return r.json()["version"]


def confirm(s, target, body=None, who="admin", company="c1"):
    target = target_of(s, target)
    if body is None:
        body = {"expected_version": version(s, target)}
    return jwt_client(s[who].user).post(url(s[company], target), body, format="json")


def outcome(r):
    return r.status_code, r.json().get("code")


def status_of(member):
    return CompanyMembership.objects.get(pk=member.pk).status


def invite(s, inviter, email, **kwargs):
    return create_invitation(Actor.api(s[inviter]), s["c1"].pk, email, **kwargs).invitation


def snapshot():
    """Every row a removal could write, by table."""
    return {
        "statuses": dict(CompanyMembership.objects.values_list("pk", "status")),
        "access_log": AccessChangeLog.objects.count(),
        "team_log": TeamChangeLog.objects.count(),
        "team_links": set(TeamMembership.objects.values_list("team_id", "membership_id")),
        "teams": set(Team.objects.values_list("pk", flat=True)),
        "invitations": dict(Invitation.objects.values_list("pk", "state")),
        "revokers": dict(Invitation.objects.values_list("pk", "revoked_by_id")),
        "job_roles": set(MembershipJobRole.objects.values_list("membership_id", "job_role_id")),
        "overrides": set(MembershipPermission.objects.values_list("membership_id", "permission_id", "effect", "value")),
        "users": set(User.objects.values_list("pk", "password", "credentials_version", "is_active", "email")),
    }


# --- success -------------------------------------------------------------------------------------


def test_an_admin_removes_a_member(svc):
    r = confirm(svc, "user")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    assert r.json() == {"id": str(svc["user"].pk), "status": "removed", "teams_left": [], "invitations_revoked": [],
                        "invitations_taken_over": [], "handoff_defaults_cleared": []}
    assert status_of(svc["user"]) == "removed"


def test_sent_invitations_revoke_may_be_given_explicitly(svc):
    r = confirm(svc, "user", {"expected_version": version(svc, "user"), "sent_invitations": "revoke"})
    assert r.status_code == 200 and status_of(svc["user"]) == "removed"


def test_an_admin_removes_another_admin(svc):
    assert confirm(svc, "admin2").status_code == 200
    assert status_of(svc["admin2"]) == "removed" and status_of(svc["admin"]) == "active"


def test_a_member_with_a_disabled_account_is_removed(svc):
    """D6: removal is how a disabled account is cleaned up."""
    User.objects.filter(pk=svc["user"].user_id).update(is_active=False)
    assert confirm(svc, "user").status_code == 200
    assert status_of(svc["user"]) == "removed"


def test_the_full_response_lists_teams_and_revoked_invitations(svc):
    a = create_team(SYSTEM, svc["c1"], "Alpha", [svc["admin2"]])
    b = create_team(SYSTEM, svc["c1"], "Bravo", [svc["admin2"], svc["ro"]])
    first, second = invite(svc, "admin2", "one@example.com"), invite(svc, "admin2", "two@example.com")
    r = confirm(svc, "admin2")
    assert r.status_code == 200
    data = r.json()
    assert data["id"] == str(svc["admin2"].pk) and data["status"] == "removed"
    assert sorted(data["teams_left"]) == sorted([str(a.pk), str(b.pk)])
    assert data["invitations_revoked"] == [str(first.pk), str(second.pk)]


# --- callers -------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "user", "ro"])
def test_non_admins_are_refused(svc, who):
    before = snapshot()
    r = confirm(svc, "ro" if who != "ro" else "user", {"expected_version": HEX}, who=who)
    assert r.json() == {"detail": "Only Admins can remove members.", "code": "not_authorized"}
    assert r.status_code == 403 and r["Cache-Control"] == "no-store"
    assert snapshot() == before


@pytest.mark.parametrize("case", ["unknown", "other_company", "bad_body", "self"])
def test_a_non_admin_is_refused_before_body_or_lookup(svc, case):
    target, body = {
        "unknown": (uuid.uuid4(), {"expected_version": HEX}),
        "other_company": (svc["other"], {"expected_version": HEX}),
        "bad_body": (svc["user"], {"nonsense": True}),
        "self": (svc["manager"], {"expected_version": HEX}),
    }[case]
    assert outcome(confirm(svc, target, body, who="manager")) == (403, "not_authorized")


def test_removing_yourself_is_refused(svc):
    before = snapshot()
    r = confirm(svc, "admin")
    assert r.status_code == 403
    assert r.json() == {"detail": "You cannot change your own access.", "code": "cannot_edit_self"}
    assert snapshot() == before


def test_the_last_admin_is_kept_by_the_service(svc, monkeypatch):
    """Unreachable through the API (an Admin other than the target always remains); forced here."""

    def refuse(target):
        raise AccessValidationError("last_admin", "A company must keep at least one active Admin.")

    monkeypatch.setattr(access_services, "_assert_keeps_an_admin", refuse)
    expected = version(svc, "admin2")
    before = snapshot()
    r = confirm(svc, "admin2", {"expected_version": expected})
    assert r.status_code == 400
    assert r.json() == {"detail": "A company must keep at least one active Admin.", "code": "last_admin"}
    assert snapshot() == before


def test_the_last_admin_cannot_be_removed_through_the_service(svc):
    """A trusted actor can reach the rule for real: the only remaining Admin stays."""
    set_membership_status(SYSTEM, svc["admin2"], "removed")
    admin = svc["admin"]
    expected = removal.removal_version(admin, removal.holdings(admin))
    with pytest.raises(AccessValidationError) as caught:
        removal.remove_member(SYSTEM, svc["c1"].pk, admin.pk, expected_version=expected)
    assert caught.value.code == "last_admin"
    assert status_of(admin) == "active"


def test_an_authorisation_failure_comes_before_a_stale_version(svc):
    """O1: a caller who may not remove learns that, not that the plan is stale."""
    assert outcome(confirm(svc, "admin", {"expected_version": HEX})) == (403, "cannot_edit_self")


# --- targets -------------------------------------------------------------------------------------


@pytest.mark.parametrize("status_", ["pending", "removed"])
def test_pending_and_removed_targets_are_not_found(svc, status_):
    target = svc["member"](svc["c1"], f"{status_}@example.com", "user", status=status_)
    before = snapshot()
    r = confirm(svc, target, {"expected_version": HEX})
    assert r.status_code == 404 and r.json() == {"detail": "No such member.", "code": "member_not_found"}
    assert snapshot() == before


def test_unknown_and_other_company_targets_are_not_found(svc):
    assert outcome(confirm(svc, uuid.uuid4(), {"expected_version": HEX})) == (404, "member_not_found")
    assert outcome(confirm(svc, svc["other"], {"expected_version": HEX})) == (404, "member_not_found")
    assert status_of(svc["other"]) == "active"


def test_confirming_twice_finds_nobody_the_second_time(svc):
    body = {"expected_version": version(svc, "user")}
    assert confirm(svc, "user", body).status_code == 200
    assert outcome(confirm(svc, "user", body)) == (404, "member_not_found")
    assert AccessChangeLog.objects.filter(target=svc["user"], kind="status").count() == 1


# --- stale plans ---------------------------------------------------------------------------------


def _stale_after(s, target, change):
    expected = version(s, target)
    change()
    before = snapshot()
    r = confirm(s, target, {"expected_version": expected})
    assert r.status_code == 409 and r["Cache-Control"] == "no-store"
    assert r.json() == {
        "detail": "What this member holds changed since the preview. Review it again.",
        "code": "stale_removal_plan",
    }
    assert snapshot() == before  # the status change made before the comparison was rolled back
    assert status_of(target_of(s, target)) == "active"


def test_a_changed_access_level_makes_the_plan_stale(svc):
    _stale_after(svc, "user", lambda: change_access_level(SYSTEM, svc["user"], "read_only"))


def test_a_new_team_link_makes_the_plan_stale(svc):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["ro"]])
    _stale_after(svc, "user", lambda: add_member(SYSTEM, team, svc["user"]))


def test_a_team_becoming_empty_on_removal_makes_the_plan_stale(svc):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["user"], svc["ro"]])
    _stale_after(svc, "user", lambda: remove_member(SYSTEM, team, svc["ro"]))


def test_a_new_job_role_makes_the_plan_stale(svc):
    sales = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    _stale_after(svc, "user", lambda: assign_job_role(svc["user"], sales))


def test_a_changed_override_value_makes_the_plan_stale(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "own"))
    _stale_after(
        svc, "user", lambda: set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "all"))
    )


def test_a_new_invitation_makes_the_plan_stale(svc):
    _stale_after(svc, "admin2", lambda: invite(svc, "admin2", "late@example.com"))


def test_a_resent_invitation_makes_the_plan_stale(svc):
    i = invite(svc, "admin2", "resent@example.com")
    _stale_after(svc, "admin2", lambda: resend_invitation(Actor.api(svc["admin2"]), svc["c1"].pk, i.pk))


def test_a_revoked_invitation_makes_the_plan_stale(svc):
    i = invite(svc, "admin2", "gone@example.com")
    _stale_after(svc, "admin2", lambda: revoke_invitation(Actor.api(svc["admin"]), svc["c1"].pk, i.pk))


def test_an_invitation_expiring_after_the_preview_makes_the_plan_stale_and_is_not_revoked(svc):
    """O5 and the expiry safeguard: nothing that expired after the preview is revoked silently."""
    i = invite(svc, "admin2", "expiring@example.com")
    _stale_after(
        svc, "admin2",
        lambda: Invitation.objects.filter(pk=i.pk).update(expires_at=timezone.now() - timedelta(seconds=1)),
    )
    i.refresh_from_db()
    assert i.state == "pending" and i.revoked_by_id is None


def test_a_made_up_version_is_stale(svc):
    assert outcome(confirm(svc, "user", {"expected_version": HEX})) == (409, "stale_removal_plan")
    assert status_of(svc["user"]) == "active"


# --- the request body ----------------------------------------------------------------------------

BAD_VERSION = ("expected_version must be the preview's version (64 hexadecimal characters).", "invalid_request")


@pytest.mark.parametrize(
    "body, expected",
    [
        ([], ("Send a JSON object with expected_version.", "invalid_request")),
        ("text", ("Send a JSON object with expected_version.", "invalid_request")),
        ({}, BAD_VERSION),
        ({"expected_version": HEX, "reason": "x"}, ("Only expected_version and sent_invitations can be sent.", "unknown_field")),
        ({"expected_version": 123}, BAD_VERSION),
        ({"expected_version": None}, BAD_VERSION),
        ({"expected_version": "abc"}, BAD_VERSION),
        ({"expected_version": HEX.upper()}, BAD_VERSION),
        ({"expected_version": HEX + "0"}, BAD_VERSION),
        # Never trimmed: whitespace anywhere is refused, a final newline included.
        ({"expected_version": " " + HEX}, BAD_VERSION),
        ({"expected_version": HEX + " "}, BAD_VERSION),
        ({"expected_version": HEX + "\n"}, BAD_VERSION),
        ({"expected_version": HEX + "\r\n"}, BAD_VERSION),
        ({"expected_version": "\t" + HEX}, BAD_VERSION),
        ({"expected_version": HEX + "\u00a0"}, BAD_VERSION),
        ({"expected_version": HEX, "sent_invitations": 1}, ("sent_invitations must be text.", "invalid_request")),
        ({"expected_version": HEX, "sent_invitations": "keep"}, ("sent_invitations must be revoke or take_over.", "invalid_handover")),
    ],
)
def test_invalid_bodies_are_refused_exactly(svc, body, expected):
    before = snapshot()
    r = confirm(svc, "user", body)
    assert r.status_code == 400 and r["Cache-Control"] == "no-store"
    assert r.json() == {"detail": expected[0], "code": expected[1]}
    assert snapshot() == before


def test_a_valid_version_with_whitespace_around_it_is_not_accepted(svc):
    """The real preview version, padded, is refused: it is not trimmed into a valid one."""
    expected = version(svc, "user")
    for padded in (f" {expected}", f"{expected}\n", f"{expected}\r\n"):
        assert outcome(confirm(svc, "user", {"expected_version": padded})) == (400, "invalid_request")
    assert status_of(svc["user"]) == "active"
    assert confirm(svc, "user", {"expected_version": expected}).status_code == 200


def _post_raw(s, who, target, **kwargs):
    return jwt_client(s[who].user).post(url(s["c1"], target_of(s, target)), **kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"format": "multipart"},
        {"content_type": "application/x-www-form-urlencoded"},
        {"content_type": "text/plain"},
    ],
    ids=["multipart", "form", "text"],
)
def test_an_admin_sending_anything_but_json_gets_415(svc, kwargs):
    expected = version(svc, "user")
    if "format" in kwargs:
        kwargs = {**kwargs, "data": {"expected_version": expected}}
    elif kwargs["content_type"] == "text/plain":
        kwargs = {**kwargs, "data": expected}
    else:
        kwargs = {**kwargs, "data": f"expected_version={expected}"}
    before = snapshot()
    r = _post_raw(svc, "admin", "user", **kwargs)
    assert r.status_code == 415 and r["Cache-Control"] == "no-store"
    assert set(r.json()) == {"detail"}  # DRF's standard 415 body (H3)
    assert snapshot() == before
    # The same version, sent as JSON, still works: nothing was used up.
    assert confirm(svc, "user", {"expected_version": expected}).status_code == 200


def test_a_non_admin_sending_a_form_is_refused_before_the_body_is_read(svc):
    r = _post_raw(
        svc, "manager", "user", data=f"expected_version={HEX}",
        content_type="application/x-www-form-urlencoded",
    )
    assert r.status_code == 403
    assert r.json() == {"detail": "Only Admins can remove members.", "code": "not_authorized"}


def test_the_preview_is_unaffected_by_the_json_only_rule(svc):
    r = jwt_client(svc["admin"].user).get(url(svc["c1"], svc["user"]))
    assert r.status_code == 200 and len(r.json()["version"]) == 64


# --- refusals reached inside the service ---------------------------------------------------------
# What changed after the tenant check is applied before calling the service, so these show that
# each refusal exists and comes before any write. That it is seen when the change commits while
# the removal waits for the company lock is for the PostgreSQL race tests (Phase 4).


def _give_holdings(s, name, invitations=0):
    """A team shared with ``ro``, a job role, and ``invitations`` pending invitations sent."""
    create_team(SYSTEM, s["c1"], f"Team of {name}", [s[name], s["ro"]])
    role = JobRole.objects.create(company=s["c1"], name=f"Role {name}", slug=f"role-{name}")
    assign_job_role(s[name], role)
    if s[name].access_level != "admin":
        set_permission_override(SYSTEM, s[name], OverrideSpec("leads.scope", "grant", "all"))
    for n in range(invitations):
        invite(s, name, f"{name}-pending{n}@example.com")


def _refused_by_service(s, name, change, code, *, stale, actor=None):
    target = s[name]
    expected = HEX if stale else removal.removal_version(target, removal.holdings(target))
    change()
    actor = actor or Actor.api(s["admin"])
    before = snapshot()
    with pytest.raises(AccessDenied) as caught:
        removal.remove_member(actor, s["c1"].pk, target.pk, expected_version=expected)
    assert caught.value.code == code
    assert snapshot() == before
    assert status_of(target) == "active"
    return caught.value


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_an_actor_demoted_after_the_tenant_check_is_refused(svc, stale):
    _give_holdings(svc, "user")
    refusal = _refused_by_service(
        svc, "user", lambda: change_access_level(SYSTEM, svc["admin"], "user"), "not_authorized", stale=stale,
    )
    assert refusal.message == "Only Admins can change membership status."


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_an_actor_removed_after_the_tenant_check_is_refused(svc, stale):
    _give_holdings(svc, "user")
    _refused_by_service(
        svc, "user", lambda: set_membership_status(SYSTEM, svc["admin"], "removed"), "actor_inactive", stale=stale,
    )


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_an_actor_whose_account_was_disabled_after_the_tenant_check_is_refused(svc, stale):
    _give_holdings(svc, "user")
    _refused_by_service(
        svc, "user", lambda: User.objects.filter(pk=svc["admin"].user_id).update(is_active=False),
        "actor_inactive", stale=stale,
    )


def _suspend(s):
    return lambda: Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED)


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_a_suspended_company_is_refused_when_the_target_sent_no_invitations(svc, stale):
    """N2: before the hardening this one went through (nothing called a service that checks)."""
    _give_holdings(svc, "user")
    refusal = _refused_by_service(svc, "user", _suspend(svc), "company_suspended", stale=stale)
    assert refusal.message == "This company is suspended."


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_a_suspended_company_is_refused_when_the_target_sent_invitations(svc, stale):
    _give_holdings(svc, "admin2", invitations=2)
    _refused_by_service(svc, "admin2", _suspend(svc), "company_suspended", stale=stale)
    assert set(Invitation.objects.filter(invited_by=svc["admin2"]).values_list("state", flat=True)) == {"pending"}


@pytest.mark.parametrize("stale", [False, True], ids=["current", "stale"])
def test_a_suspended_company_is_refused_to_the_system_actor_too(svc, stale):
    """H4. (Django admin removal goes through set_membership_status alone and is unchanged.)"""
    _give_holdings(svc, "user")
    _refused_by_service(svc, "user", _suspend(svc), "company_suspended", stale=stale, actor=SYSTEM)


def test_a_company_suspended_before_the_request_is_refused_by_the_tenant_check(svc):
    _give_holdings(svc, "admin2", invitations=1)
    expected = version(svc, "admin2")
    _suspend(svc)()
    before = snapshot()
    r = confirm(svc, "admin2", {"expected_version": expected})
    assert r.status_code == 403 and r["Cache-Control"] == "no-store"
    assert r.json() == {"detail": "This company is suspended."}
    assert snapshot() == before


def test_the_suspension_refusal_is_mapped_to_403_with_a_code(svc, monkeypatch):
    """H2: a suspension the service sees (committed after the tenant check) answers with its code."""
    expected = version(svc, "user")
    real = removal.removable_member

    def suspend_then_look(company_id, membership_id):
        found = real(company_id, membership_id)
        _suspend(svc)()  # lands between the tenant check and the company lock
        return found

    monkeypatch.setattr(removal, "removable_member", suspend_then_look)
    before = snapshot()
    r = confirm(svc, "user", {"expected_version": expected})
    assert r.status_code == 403 and r["Cache-Control"] == "no-store"
    assert r.json() == {"detail": "This company is suspended.", "code": "company_suspended"}
    assert snapshot() == before


# --- invitations ---------------------------------------------------------------------------------


def test_every_pending_invitation_they_sent_is_revoked_by_the_admin(svc):
    sent = [invite(svc, "admin2", f"guest{n}@example.com") for n in range(3)]
    before = timezone.now()
    r = confirm(svc, "admin2")
    assert r.json()["invitations_revoked"] == [str(i.pk) for i in sent]
    for i in sent:
        i.refresh_from_db()
        assert i.state == "revoked" and i.revoked_by_id == svc["admin"].pk
        assert i.revoked_at is not None and i.revoked_at >= before


def test_one_invitation(svc):
    i = invite(svc, "admin2", "single@example.com")
    assert confirm(svc, "admin2").json()["invitations_revoked"] == [str(i.pk)]


def test_other_invitations_are_left_alone(svc):
    mine = invite(svc, "admin2", "mine@example.com")
    someone_elses = invite(svc, "admin", "theirs@example.com")
    already = invite(svc, "admin2", "already@example.com")
    revoke_invitation(Actor.api(svc["admin"]), svc["c1"].pk, already.pk)
    expired = invite(svc, "admin2", "expired@example.com")
    Invitation.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(minutes=5))
    other_admin = svc["member"](svc["c2"], "admin-b@example.com", "admin")
    elsewhere = create_invitation(Actor.api(other_admin), svc["c2"].pk, "far@example.com").invitation

    assert confirm(svc, "admin2").json()["invitations_revoked"] == [str(mine.pk)]
    states = dict(Invitation.objects.values_list("pk", "state"))
    assert states[someone_elses.pk] == "pending"
    assert states[expired.pk] == "pending"  # O6: expired already, left as it is
    assert states[elsewhere.pk] == "pending"
    already.refresh_from_db()
    assert already.state == "revoked" and already.revoked_by_id == svc["admin"].pk  # unchanged


# --- teams and audit -----------------------------------------------------------------------------


def test_team_links_are_dropped_with_team_audit_entries(svc):
    alone = create_team(SYSTEM, svc["c1"], "Alone", [svc["user"]])
    shared = create_team(SYSTEM, svc["c1"], "Shared", [svc["user"], svc["ro"]])
    team_log = TeamChangeLog.objects.count()
    assert confirm(svc, "user").status_code == 200
    assert not TeamMembership.objects.filter(membership=svc["user"]).exists()
    assert set(TeamMembership.objects.filter(team=shared).values_list("membership_id", flat=True)) == {svc["ro"].pk}
    assert Team.objects.filter(pk=alone.pk).exists()  # left empty, still there
    entries = TeamChangeLog.objects.order_by("created_at")[team_log:]
    assert sorted(e.team_id for e in entries) == sorted([alone.pk, shared.pk])
    assert all(
        e.kind == "member_removed" and e.membership_id == svc["user"].pk
        and e.actor_id == svc["admin"].pk and e.source == "api"
        for e in entries
    )


def test_exactly_one_access_audit_entry_is_written(svc):
    last = AccessChangeLog.objects.filter(target=svc["user"]).exclude(sequence=None).order_by("-sequence").first()
    count = AccessChangeLog.objects.count()
    assert confirm(svc, "user").status_code == 200
    assert AccessChangeLog.objects.count() == count + 1
    entry = AccessChangeLog.objects.get(target=svc["user"], kind="status")
    assert (entry.old_value, entry.new_value) == ("active", "removed")
    assert entry.actor_id == svc["admin"].pk and entry.source == "api" and entry.company_id == svc["c1"].pk
    assert entry.sequence == (last.sequence + 1 if last else 1)


def test_job_roles_overrides_and_the_account_are_kept(svc):
    sales = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    assign_job_role(svc["user"], sales)
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "all"))
    before = snapshot()
    assert confirm(svc, "user").status_code == 200
    after = snapshot()
    assert after["job_roles"] == before["job_roles"]
    assert after["overrides"] == before["overrides"]
    assert after["users"] == before["users"]  # password, credentials version, active flag, email


# --- all or nothing ------------------------------------------------------------------------------


def test_a_failure_on_the_second_invitation_rolls_everything_back(svc, monkeypatch):
    create_team(SYSTEM, svc["c1"], "Alpha", [svc["admin2"], svc["ro"]])
    first, second = invite(svc, "admin2", "first@example.com"), invite(svc, "admin2", "second@example.com")
    expected = version(svc, "admin2")
    real = removal.revoke_invitation
    calls = []

    def flaky(actor, company_id, invitation_id):
        calls.append(invitation_id)
        if len(calls) == 2:
            raise AccessValidationError("invitation_not_pending", "The invitation is not pending.")
        return real(actor, company_id, invitation_id)

    monkeypatch.setattr(removal, "revoke_invitation", flaky)
    before = snapshot()
    r = confirm(svc, "admin2", {"expected_version": expected})
    assert r.status_code == 400 and r.json()["code"] == "invitation_not_pending"
    assert calls == [first.pk, second.pk]  # the first one WAS revoked inside the transaction
    assert snapshot() == before  # ... and rolled back with the status, team links and audit rows
    first.refresh_from_db()
    assert first.state == "pending" and first.revoked_by_id is None


# --- other workspaces ----------------------------------------------------------------------------


def test_access_ends_here_and_nowhere_else(svc):
    user = svc["user"].user
    CompanyMembership.objects.create(
        company=svc["c2"], user=user, status="active", access_level="user", joined_at=timezone.now(),
    )
    client = jwt_client(user)
    assert client.get(reverse("company-me", kwargs={"company_id": svc["c1"].pk})).status_code == 200
    assert confirm(svc, "user").status_code == 200
    assert client.get(reverse("company-me", kwargs={"company_id": svc["c1"].pk})).status_code == 404
    assert client.get(reverse("company-me", kwargs={"company_id": svc["c2"].pk})).status_code == 200
    workspaces = client.get(reverse("auth-me-workspaces")).json()["results"]
    assert [w["id"] for w in workspaces] == [str(svc["c2"].pk)]


# --- query count ---------------------------------------------------------------------------------


def _measure_post(s, target):
    body = {"expected_version": version(s, target)}
    client = jwt_client(s["admin"].user)
    with CaptureQueriesContext(connection) as ctx:
        r = client.post(url(s["c1"], target_of(s, target)), body, format="json")
    measured = len(ctx.captured_queries)
    assert r.status_code == 200, r.content
    return measured


def test_the_query_count_is_fixed_plus_a_constant_per_invitation(svc):
    # Admin targets throughout: removing an Admin also runs the last-Admin check (one query).
    counts = {}
    for n in (0, 2, 4):
        name = f"admin_{n}"
        svc[name] = svc["member"](svc["c1"], f"{name}@example.com", "admin")
        for k in range(n):
            invite(svc, name, f"{name}-guest{k}@example.com")
        counts[n] = _measure_post(svc, name)
    per_invitation = (counts[4] - counts[2]) // 2
    assert counts[4] - counts[2] == 2 * per_invitation  # linear in the number of invitations
    assert counts[2] - counts[0] == 2 * per_invitation + 1  # plus the invitations' job roles, read once
    # Measured on SQLite: 22 with no invitations (21 for a non-Admin target), 8 per invitation.
    # (D2.2c-3 H5: +1, the hand-off defaults read with the holdings; nothing is written when the
    # member is nobody's default.)
    assert counts[0] <= 22 and per_invitation <= 8
    assert _measure_post(svc, "user") <= 21


# --- OpenAPI -------------------------------------------------------------------------------------


def test_post_is_documented(svc):
    schema = SchemaGenerator().get_schema(request=None, public=True)
    post = schema["paths"]["/api/v1/companies/{company_id}/members/{membership_id}/removal/"]["post"]
    assert post["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/RemovalRequest")
    assert set(post["responses"]) == {"200", "400", "403", "404", "409"}
    assert post["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/RemovalResult")
    field = schema["components"]["schemas"]["RemovalRequest"]["properties"]["expected_version"]
    assert field["pattern"] == "^[0-9a-f]{64}$"
    assert field["minLength"] == 64 and field["maxLength"] == 64
    assert set(post["requestBody"]["content"]) == {"application/json"}  # JSON only
