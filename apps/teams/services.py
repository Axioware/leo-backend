"""
Team management services: the supported way to read and change teams.

Every function takes an ``apps.access.actors.Actor``:
  * API: an ACTIVE member of the company holding ``team.teams`` (Admins always
    do; Users only by an Admin's grant; Read Only never; job roles never count);
  * system: trusted internal code.
Teams have no Django-admin screen, so operator actors are refused.

Every write runs in one transaction, takes the company row lock FIRST (the same
mutex as the access services, so it serialises with status changes and
offboarding), writes its TeamChangeLog entries in that transaction, and is run
again if PostgreSQL picks it as a deadlock victim.

Errors are AccessDenied (403) and AccessValidationError with a stable code:
company_not_found, team_not_found, name_required, name_too_long,
members_required, duplicate_member, member_not_found, member_not_active,
already_member, not_a_member, last_member.
"""

from dataclasses import dataclass

from django.db import transaction

from apps.access import actors, resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.accounts.models import Company, CompanyMembership
from apps.common.retry import retry_on_deadlock

from .links import record
from .models import NAME_MAX_LENGTH, Team, TeamChangeLog, TeamMembership

PERMISSION = "team.teams"
ACTIVE = CompanyMembership.Status.ACTIVE
Kind = TeamChangeLog.Kind


@dataclass(frozen=True)
class _Ctx:
    company_id: object
    source: str
    actor_membership: CompanyMembership | None


def _pk(value):
    return getattr(value, "pk", value)


def _authorize(actor, company_id, *, lock=False):
    """Return the acting membership (None for the system) or raise AccessDenied."""
    if not isinstance(actor, actors.Actor):
        raise TypeError("actor must be an apps.access.actors.Actor")
    if actor.source == actors.SYSTEM:
        return None
    if actor.source != actors.API:
        raise AccessDenied("not_authorized", "Teams are managed by company members.")
    queryset = CompanyMembership.objects.all()
    if lock:
        queryset = queryset.select_for_update()
    membership = queryset.filter(pk=actor.membership_id).first()
    if membership is None or membership.company_id != company_id:
        raise AccessDenied("cross_company", "Actor and target are in different companies.")
    if membership.status != ACTIVE:
        raise AccessDenied("actor_inactive", "The acting membership is not active.")
    if not resolver.has_perm(membership, PERMISSION):
        raise AccessDenied("not_authorized", "You are not allowed to manage teams.")
    return membership


def _open(actor, company_id):
    """Lock the company, then authorize. Call inside atomic()."""
    company = Company.objects.select_for_update(no_key=True).filter(pk=company_id).first()
    if company is None:
        raise AccessValidationError("company_not_found", "No such company.")
    return _Ctx(company.pk, actor.source, _authorize(actor, company.pk, lock=True))


def _team_company(actor, team_id):
    """
    The company of a team. A member of another company gets the same answer as
    for a team that does not exist.
    """
    company_id = Team.objects.filter(pk=team_id).values_list("company_id", flat=True).first()
    if company_id is not None and getattr(actor, "source", None) == actors.API:
        own = CompanyMembership.objects.filter(
            pk=actor.membership_id, company_id=company_id
        ).exists()
        if not own:
            company_id = None
    if company_id is None:
        raise AccessValidationError("team_not_found", "No such team.")
    return company_id


def _open_team(actor, team_id):
    ctx = _open(actor, _team_company(actor, team_id))
    team = Team.objects.select_for_update().filter(pk=team_id).first()
    if team is None:  # deleted while this call waited for the company
        raise AccessValidationError("team_not_found", "No such team.")
    return ctx, team


def _log(ctx, team_id, kind, **kwargs):
    record(ctx.company_id, team_id, kind, source=ctx.source,
           actor=ctx.actor_membership, **kwargs)


def _clean_name(name):
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        raise AccessValidationError("name_required", "Give the team a name.")
    if len(name) > NAME_MAX_LENGTH:
        raise AccessValidationError(
            "name_too_long", f"A team name has at most {NAME_MAX_LENGTH} characters."
        )
    return name


def _active_members(ctx, ids):
    """
    The memberships for ``ids``. An id from another company is answered exactly
    like an id that does not exist. A pending or removed membership, or one whose
    account is switched off (``User.is_active`` false), is refused as not active.

    The account is read, not locked: an account switched off right after this check
    ends up exactly as one switched off after joining the team (deactivation keeps
    team links; leaving the company drops them).
    """
    found = list(
        CompanyMembership.objects.filter(company_id=ctx.company_id, pk__in=ids).select_related("user")
    )
    if len(found) != len(ids):
        raise AccessValidationError("member_not_found", "No such member.")
    if any(m.status != ACTIVE or not m.user.is_active for m in found):
        raise AccessValidationError("member_not_active", "Only active members can be added.")
    return found


def _link(ctx, team, membership):
    link = TeamMembership.objects.create(
        company_id=ctx.company_id, team=team, membership=membership,
        added_by=ctx.actor_membership,
    )
    _log(ctx, team.pk, Kind.MEMBER_ADDED, membership_id=membership.pk)
    return link


# --- writes --------------------------------------------------------------------


def create_team(actor, company, name, members):
    """A team with its first members (memberships or their ids), atomically."""
    # Read the iterable once, here, so a deadlock retry sees the same ids.
    return _create_team(actor, _pk(company), name, [_pk(m) for m in members])


@retry_on_deadlock
def _create_team(actor, company_id, name, member_ids):
    with transaction.atomic():
        ctx = _open(actor, company_id)
        name = _clean_name(name)
        if not member_ids:
            raise AccessValidationError("members_required", "Pick at least one person.")
        if len({str(i) for i in member_ids}) != len(member_ids):
            raise AccessValidationError("duplicate_member", "A person appears more than once.")
        members = _active_members(ctx, member_ids)
        team = Team.objects.create(
            company_id=ctx.company_id, name=name, created_by=ctx.actor_membership
        )
        _log(ctx, team.pk, Kind.CREATED, new=name)
        for membership in members:
            _link(ctx, team, membership)
        return team


@retry_on_deadlock
def rename_team(actor, team, name):
    with transaction.atomic():
        ctx, team = _open_team(actor, _pk(team))
        name = _clean_name(name)
        if name != team.name:
            old, team.name = team.name, name
            team.save(update_fields=["name", "updated_at"])
            _log(ctx, team.pk, Kind.RENAMED, old=old, new=name)
        return team


@retry_on_deadlock
def delete_team(actor, team):
    """Delete the team and its links only. Nobody leaves the company."""
    with transaction.atomic():
        ctx, team = _open_team(actor, _pk(team))
        _log(ctx, team.pk, Kind.DELETED, old=team.name)
        team.delete()


@retry_on_deadlock
def add_member(actor, team, membership):
    with transaction.atomic():
        ctx, team = _open_team(actor, _pk(team))
        (member,) = _active_members(ctx, [_pk(membership)])
        if TeamMembership.objects.filter(team=team, membership=member).exists():
            raise AccessValidationError("already_member", "Already on this team.")
        return _link(ctx, team, member)


@retry_on_deadlock
def remove_member(actor, team, membership):
    """Take one person off one team. The last person cannot be removed."""
    with transaction.atomic():
        ctx, team = _open_team(actor, _pk(team))
        link = TeamMembership.objects.filter(team=team, membership_id=_pk(membership)).first()
        if link is None:
            raise AccessValidationError("not_a_member", "That person is not on this team.")
        if not TeamMembership.objects.filter(team=team).exclude(pk=link.pk).exists():
            raise AccessValidationError(
                "last_member", "A team keeps at least one person. Delete the team instead."
            )
        membership_id = link.membership_id
        link.delete()
        _log(ctx, team.pk, Kind.MEMBER_REMOVED, membership_id=membership_id)


# --- reads ---------------------------------------------------------------------


MEMBER_ORDER = ("first_name", "last_name", "email", "pk")


def team_member_links():
    """Links with their person, in display order (also used for prefetching)."""
    return TeamMembership.objects.select_related("membership__user").order_by(
        *(f"membership__user__{f}" for f in MEMBER_ORDER)
    )


def list_team_members(actor, team):
    company_id = _team_company(actor, _pk(team))
    _authorize(actor, company_id)
    return team_member_links().filter(company_id=company_id, team_id=_pk(team))


def list_unassigned_members(actor, company):
    """Active members (active membership AND active account) of the company who are on no team."""
    company_id = _pk(company)
    _authorize(actor, company_id)
    return (
        CompanyMembership.objects.filter(
            company_id=company_id, status=ACTIVE, user__is_active=True, team_links__isnull=True
        )
        .select_related("user")
        .order_by(*(f"user__{f}" for f in MEMBER_ORDER[:-1]), "pk")
    )
