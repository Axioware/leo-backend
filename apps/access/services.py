"""
Access management services: the ONLY supported way to change a membership's
access level or status, or its permission overrides.

Every function
  * is run again from the start if PostgreSQL picks its transaction as a
    deadlock victim (``apps.common.retry``), unless the caller already has a
    transaction open;
  * runs in one transaction and writes its AccessChangeLog entries in it, so a
    failure leaves neither a partial change nor a stray log row;
  * takes the company row lock FIRST (SELECT ... FOR NO KEY UPDATE). All access
    mutations of a company are therefore serialised, which is what makes the
    last-active-Admin check safe under concurrent requests. Any future code that
    changes who is an active Admin must take the same lock (``_open``). Rows that
    merely reference the company can still be inserted meanwhile;
  * override writes then lock their override rows FOR UPDATE, and after those
    the permission rows they write FOR SHARE, in code order
    (``_lock_permissions``). Permission rows are global, so they are never
    locked exclusively here: companies do not block each other, while a catalog
    change waits for writers and writers wait for it;
  * re-reads the target and the actor from the database. Instances passed in
    only identify rows; their (possibly stale) field values are never used;
  * takes the company from the target row, never from the caller.

Rules (see also access.actors for operators and the system):
  * the actor is an ACTIVE member of the target's company;
  * access/override changes need Admin or the ``team.manage_access`` permission;
    status changes need Admin;
  * nobody changes their own access, status or overrides;
  * only an Admin changes an Admin or creates one;
  * a company never loses its last active Admin (but a company that already has
    none can still be repaired);
  * a non-Admin manager cannot raise a target's permission above what the
    manager holds (ordered choices compared by rank); a pending target is judged
    by what it would hold once active;
  * a first activation is refused while any increase that still contributes to
    the member's access (grant, level raise, cleared deny) exceeds its maker's
    current authority, or cannot be verified from the change log
    (``_assert_pending_access_authorized``); an Admin resolves it with
    ``approve_pending_access`` (of the history it reviewed: ``expected_sequence``);
  * a few permissions (``admin_grant_only``, e.g. team.teams) are granted by
    Admins only;
  * admin-only permissions are never granted to non-Admins, Read Only members
    only receive read-only-safe grants, Admins take no overrides;
  * removal keeps job-role assignments and permission overrides (history), and
    drops the person's team links.

Direct writes to ``access_level`` / ``status`` elsewhere bypass all of this. An
architecture test fails the build if application code does that.
"""

from dataclasses import dataclass, field

from django.db import connection, transaction
from django.db.models import F, Max, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership, User
from apps.common.retry import retry_on_deadlock
from apps.teams.links import unlink_membership

from . import actors, registry, resolver
from .exceptions import AccessDenied, AccessValidationError
from .models import AccessChangeLog, MembershipPermission, Permission

Status = CompanyMembership.Status
AccessLevel = CompanyMembership.AccessLevel

# Allowed membership status transitions.
TRANSITIONS = {
    Status.PENDING: {Status.ACTIVE, Status.REMOVED},
    Status.ACTIVE: {Status.REMOVED},
    Status.REMOVED: {Status.ACTIVE},
}


@dataclass(frozen=True)
class OverrideSpec:
    """One desired override: effect 'grant' or 'deny'; value only for choice grants."""

    code: str
    effect: str
    value: str = ""


@dataclass(frozen=True)
class AccessResult:
    changed: bool
    log_entries: tuple = field(default_factory=tuple)


@dataclass
class _Ctx:
    actor: actors.Actor
    target: CompanyMembership
    actor_membership: CompanyMembership | None
    operator_user: User | None
    trusted: bool  # operator or system: skips membership authorization + ceiling
    # The actor's override rows as of the last _read_overrides(); permission
    # check and grant ceiling both use these. Empty unless the actor is limited.
    actor_rows: tuple = ()


# --- opening a unit of work --------------------------------------------------


def _open(actor, target):
    """Lock the company, then re-read target and actor. Call inside atomic()."""
    if not isinstance(actor, actors.Actor):
        raise TypeError("actor must be an apps.access.actors.Actor")
    target_id = getattr(target, "pk", target)

    company_id = (
        CompanyMembership.objects.filter(pk=target_id)
        .values_list("company_id", flat=True)
        .first()
    )
    if company_id is None:
        raise AccessValidationError("target_not_found", "No such membership.")
    # The mutex for every access change in this company. Taken before any check
    # that depends on who is an active Admin.
    Company.objects.select_for_update(no_key=True).get(pk=company_id)
    target = CompanyMembership.objects.select_for_update().get(pk=target_id)

    actor_membership = operator_user = None
    trusted = False
    if actor.source == actors.API:
        actor_membership = (
            CompanyMembership.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(pk=actor.membership_id)
            .first()
        )
        if actor_membership is None or actor_membership.company_id != target.company_id:
            raise AccessDenied("cross_company", "Actor and target are in different companies.")
        if actor_membership.status != Status.ACTIVE or not actor_membership.user.is_active:
            raise AccessDenied("actor_inactive", "The acting membership is not active.")
    elif actor.source == actors.DJANGO_ADMIN:
        # Fresh user row, so permissions are not read from a stale cache.
        user = User.objects.filter(pk=actor.user_id).first()
        if not (
            user is not None
            and user.is_active
            and user.is_staff
            and user.has_perm(actors.OPERATOR_PERMISSION)
        ):
            raise AccessDenied(
                "operator_not_authorized", "Not authorized as a platform operator."
            )
        operator_user = user
        trusted = True
        actor_membership = CompanyMembership.objects.filter(
            user_id=user.pk, company_id=target.company_id, status=Status.ACTIVE
        ).first()
    else:  # system
        trusted = True
    return _Ctx(actor, target, actor_membership, operator_user, trusted)


def _authorize(ctx, *, needs_admin):
    """Membership-based authorization. ``needs_admin`` is for status changes."""
    target, actor_m = ctx.target, ctx.actor_membership
    if actor_m is not None and actor_m.pk == target.pk:
        raise AccessDenied("cannot_edit_self", "You cannot change your own access.")
    if ctx.trusted:
        return
    is_admin = actor_m.access_level == AccessLevel.ADMIN
    if needs_admin:
        if not is_admin:
            raise AccessDenied("not_authorized", "Only Admins can change membership status.")
    elif not is_admin and not resolver.resolve_values(
        actor_m.access_level, True, ctx.actor_rows
    )["team.manage_access"]:
        raise AccessDenied("not_authorized", "You are not allowed to manage access.")
    if target.access_level == AccessLevel.ADMIN and not is_admin:
        raise AccessDenied("only_admin_manages_admin", "Only an Admin can change an Admin.")


def _limited(ctx):
    """True for a membership actor whose own overrides decide what is allowed."""
    return not ctx.trusted and ctx.actor_membership.access_level != AccessLevel.ADMIN


def _override_rows(company_id, membership_ids):
    """
    {membership_id: [(code, is_active, effect, value)]}, read in ONE statement.
    Keep it one: a catalog sync can commit between two statements, but a single
    statement sees it entirely or not at all.
    """
    rows = {pk: [] for pk in membership_ids}
    for pk, *row in MembershipPermission.objects.filter(
        company_id=company_id, membership_id__in=membership_ids
    ).values_list(
        "membership_id", "permission__code", "permission__is_active", "effect", "value"
    ):
        rows[pk].append(tuple(row))
    return rows


def _read_overrides(ctx):
    """
    Return the target's override rows and, for a limited actor, refresh
    ``ctx.actor_rows`` from the same statement.
    """
    ids = [ctx.target.pk]
    if _limited(ctx):
        ids.append(ctx.actor_membership.pk)
    rows = _override_rows(ctx.target.company_id, ids)
    if _limited(ctx):
        ctx.actor_rows = rows[ctx.actor_membership.pk]
    return rows[ctx.target.pk]


def _latent(rows):
    """
    Treat every override as in force, retired permission or not. A retired
    permission's overrides are ignored for now but come back with it, so a
    change must be judged by what it will mean then (also for pending members).
    """
    return [(code, True, effect, value) for code, _, effect, value in rows]


def _held(access_level, rows):
    """
    What a membership holds for passing on: the lower of its permissions now and
    its permissions with every retired override back in force.
    """
    now = resolver.resolve_values(access_level, True, rows)
    later = resolver.resolve_values(access_level, True, _latent(rows))
    return {d.code: min(now[d.code], later[d.code], key=d.rank) for d in registry.all_definitions()}


def _assert_ceiling(ctx, before, after):
    """
    A non-Admin manager cannot raise anything above what they hold. Applied to
    the target's values before and after the change, so it covers grants,
    clearing a deny and access-level changes alike. Lowering is free.

    ``before``/``after`` are what the target holds, or for a pending member what
    they WOULD hold once active (resolve with ``active=True``), with retired
    overrides counted (``_latent``): a pending member has no permissions, but
    what is stored takes effect on activation.
    """
    if not _limited(ctx):
        return
    mine = _held(ctx.actor_membership.access_level, ctx.actor_rows)
    for definition in registry.all_definitions():
        code = definition.code
        gained = definition.rank(after[code]) > definition.rank(before[code])
        if gained and definition.rank(mine[code]) < definition.rank(after[code]):
            raise AccessDenied(
                "exceeds_grant_ceiling",
                f"You cannot give a permission you do not hold at that level ({code}).",
            )


def _assert_no_admin_only_grant(changed_codes, desired):
    """Some grants are an Admin's to hand out, whatever the manager holds."""
    for code in changed_codes:
        new = desired.get(code)
        if new and new[0] == "grant" and registry.get_definition(code).admin_grant_only:
            raise AccessDenied("only_admin_grants", f"Only an Admin can grant {code}.")


# --- first activation: who raised this pending member's access ------------------
#
# A pending member holds nothing, but whatever was stored on them takes effect on
# activation. At FIRST activation (joined_at empty) every increase that still
# contributes to their access is checked against the CURRENT authority of
# whoever made it. Increases are found by replaying the member's change log in
# ``sequence`` order from the default state (level "user", no overrides):
#
#   * two views are kept per permission: the member's own level ("level view")
#     and a User-level view of the stored overrides ("override view"), so an
#     override hidden by the member's level (Read Only, or Admin) is still
#     accounted for and cannot wake up when the level changes;
#   * each rank step of a permission's value has ONE contributor: whoever last
#     raised the value across that step. Lowering never adds a contributor, it
#     only removes the steps above it, so the original grantor stays responsible
#     for what remains and several people can each answer for one step;
#   * retired permissions count as in force.
#
# FAIL CLOSED: if the history cannot be replayed to exactly the stored state
# (a missing or unordered entry, an unexplained starting level), activation is
# refused until an Admin approves the access as it is (approve_pending_access),
# which restarts the replay from that approval.


@dataclass(frozen=True)
class _Contributor:
    source: str
    actor_id: object
    operator_id: object
    via: str  # grant, cleared, level, admin_level, approved


class _Unverifiable(Exception):
    pass


LEVEL_VIEW, OVERRIDE_VIEW = "level", "override"
_ACCESS_LOG_KINDS = (
    AccessChangeLog.Kind.ACCESS_LEVEL, AccessChangeLog.Kind.GRANT, AccessChangeLog.Kind.DENY,
    AccessChangeLog.Kind.CLEARED, AccessChangeLog.Kind.APPROVED, AccessChangeLog.Kind.CREATED,
)


def _parse(text):
    """The inverse of ``_fmt``: "" -> None, "deny", "grant", "grant:value"."""
    if not text:
        return None
    effect, _, value = text.partition(":")
    return (effect, value)


def _views(level, overrides):
    rows = [(code, True, effect, value) for code, (effect, value) in overrides.items()]
    return {
        LEVEL_VIEW: resolver.resolve_values(level, True, rows),
        OVERRIDE_VIEW: resolver.resolve_values(AccessLevel.USER, True, rows),
    }


def _replay(target, entries, stored):
    """
    Return ({(view, code): [contributor or None per rank step]}, unknown) where
    ``unknown`` lists (contributor, code) for increases of codes the registry no
    longer has. Raises _Unverifiable. ``stored`` is {code: (effect, value)}.
    """
    entries = [e for e in entries if e["kind"] in _ACCESS_LOG_KINDS]
    approvals = [
        e for e in entries
        if e["kind"] == AccessChangeLog.Kind.APPROVED and e["code"] is None
    ]
    creations = [e for e in entries if e["kind"] == AccessChangeLog.Kind.CREATED]
    if any(e["sequence"] is None for e in approvals):
        raise _Unverifiable("an approval has no sequence number")
    steps = {}

    def contributor(e, via):
        return _Contributor(e["source"], e["actor_id"], e["operator_id"], via)

    def settle(who):
        views = _views(level, overrides)
        for view, values in views.items():
            for d in registry.all_definitions():
                chain = steps.setdefault((view, d.code), [])
                rank = d.rank(values[d.code])
                if rank > len(chain):
                    chain.extend([who] * (rank - len(chain)))
                elif rank < len(chain):
                    del chain[rank:]

    overrides = {}
    if approvals:
        start = max(approvals, key=lambda e: e["sequence"])
        events = sorted(
            (e for e in entries if e["sequence"] is not None and e["sequence"] > start["sequence"]),
            key=lambda e: e["sequence"],
        )
        level = start["new"]
        if level not in AccessLevel.values:
            raise _Unverifiable("an approval records an unknown access level")
        settle(contributor(start, "approved"))  # the approver answers for what they approved
    else:
        if any(e["sequence"] is None for e in entries):
            raise _Unverifiable("some changes were recorded without an order")
        events = sorted(entries, key=lambda e: e["sequence"])
        if creations:
            # The recorded starting point: exactly one, and the very first entry.
            if len(creations) > 1 or events[0] is not creations[0]:
                raise _Unverifiable("the creation record is not the first entry")
            created = events.pop(0)
            level = created["new"]
            if level not in AccessLevel.values:
                raise _Unverifiable("the creation record has an unknown access level")
            # A User or Read Only start needs nobody's authority; an Admin start
            # is the creator's act, like any other raise to Admin.
            settle(contributor(created, "admin_level") if level == AccessLevel.ADMIN else None)
        else:
            # Never recorded (created before creation was recorded): infer it.
            first = next(
                (e for e in events if e["kind"] == AccessChangeLog.Kind.ACCESS_LEVEL), None
            )
            level = first["old"] if first else target.access_level
            if level not in (AccessLevel.USER, AccessLevel.READ_ONLY):
                raise _Unverifiable(f"it started at an unexplained access level ({level})")
            settle(None)  # the default state needs nobody's authority

    owners = {}  # code the registry lacks -> who last stored a grant of it
    for e in events:
        kind = e["kind"]
        if kind == AccessChangeLog.Kind.CREATED:
            raise _Unverifiable("a creation record is not the first entry")
        if kind == AccessChangeLog.Kind.ACCESS_LEVEL:
            if e["old"] != level or e["new"] not in AccessLevel.values:
                raise _Unverifiable("an access level change does not follow from the last one")
            level = e["new"]
            via = "admin_level" if level == AccessLevel.ADMIN else "level"
        else:
            code = e["code"]
            if kind != AccessChangeLog.Kind.APPROVED and e["old"] != _fmt(overrides.get(code)):
                raise _Unverifiable(f"a change to {code} does not follow from the last one")
            new = _parse(e["new"])
            if new is None:
                overrides.pop(code, None)
            else:
                overrides[code] = new
            via = {"cleared": "cleared", "approved": "approved"}.get(kind, "grant")
            try:
                registry.get_definition(code)
            except registry.UnknownPermission:
                # Cannot be ranked, so only the final state counts: whoever last
                # stored the grant that is still there answers for it.
                if new is not None and new[0] == "grant":
                    owners[code] = contributor(e, via)
                else:
                    owners.pop(code, None)
        settle(contributor(e, via))

    if level != target.access_level or overrides != stored:
        raise _Unverifiable("the recorded changes do not add up to the stored access")
    # Only a grant still stored needs an owner: a clear or a deny leaves nothing.
    unknown = [
        (who, code) for code, who in owners.items() if overrides.get(code, ("",))[0] == "grant"
    ]
    return steps, unknown


def _contributor_facts(company_id, membership_ids):
    """
    {membership_id: (status, access_level, account_is_active, override rows)} in
    ONE statement, so membership, account and overrides (with the catalog's
    retired flags) come from a single snapshot.
    """
    facts = {}
    for pk, status, level, account, code, retired, effect, value in CompanyMembership.objects.filter(
        company_id=company_id, pk__in=membership_ids
    ).values_list(
        "pk", "status", "access_level", "user__is_active",
        "permission_overrides__permission__code", "permission_overrides__permission__is_active",
        "permission_overrides__effect", "permission_overrides__value",
    ):
        entry = facts.setdefault(pk, (status, level, account, []))
        if code is not None:
            entry[3].append((code, retired, effect, value))
    return facts


def _may_vouch(who, code, rank, facts, operators):
    """Does ``who`` still have the authority to have raised ``code`` to ``rank``?"""
    if who.source == actors.SYSTEM:
        return True
    if who.source == actors.DJANGO_ADMIN and who.actor_id is None:
        return who.operator_id in operators
    fact = facts.get(who.actor_id)
    if fact is None:
        return False
    status, level, account_active, rows = fact
    if not account_active:
        return False  # a switched-off account authorizes nothing
    if who.source == actors.DJANGO_ADMIN:
        return True  # acted as a platform operator, not as this member
    if who.source != actors.API or status != Status.ACTIVE:
        return False
    if level == AccessLevel.ADMIN:
        return True
    if who.via in ("approved", "admin_level"):
        return False  # only an Admin approves or makes an Admin
    try:
        definition = registry.get_definition(code)
    except registry.UnknownPermission:
        return False  # cannot be judged: only an Admin stands behind it
    if who.via == "grant" and definition.admin_grant_only:
        return False
    mine = _held(level, rows)
    return bool(mine["team.manage_access"]) and definition.rank(mine[code]) >= rank


def _assert_pending_access_authorized(target):
    """
    Refuse a first activation unless every increase still contributing to the
    member's access is within its maker's current authority (see above).
    Writes nothing. Call under the company lock: the history and the stored
    access cannot change meanwhile; the people involved are read in one
    statement.
    """
    stored_rows = _override_rows(target.company_id, [target.pk])[target.pk]
    stored = {code: (effect, value) for code, _, effect, value in stored_rows}
    entries = [
        {"sequence": s, "kind": k, "code": c, "old": o, "new": n,
         "source": src, "actor_id": a, "operator_id": op}
        for s, k, c, o, n, src, a, op in AccessChangeLog.objects.filter(
            company_id=target.company_id, target_id=target.pk
        ).values_list(
            "sequence", "kind", "permission__code", "old_value", "new_value",
            "source", "actor_id", "operator_id",
        )
    ]
    try:
        steps, unknown = _replay(target, entries, stored)
    except _Unverifiable as exc:
        raise AccessValidationError(
            "unverifiable_pending_access",
            f"Cannot activate: the record of how this member's access was set cannot be "
            f"verified ({exc}). An Admin must review and approve it first.",
        ) from None

    needed = {}  # contributor -> {code: highest rank they answer for}
    for (_, code), chain in steps.items():
        for rank, who in enumerate(chain, start=1):
            if who is not None:
                answers = needed.setdefault(who, {})
                answers[code] = max(answers.get(code, 0), rank)
    for who, code in unknown:
        needed.setdefault(who, {}).setdefault(code, 0)
    if not needed:
        return

    actor_ids = sorted({w.actor_id for w in needed if w.actor_id is not None})
    facts = _contributor_facts(target.company_id, actor_ids)
    operator_ids = {w.operator_id for w in needed if w.operator_id is not None}
    operators = set(
        User.objects.filter(pk__in=operator_ids, is_active=True).values_list("pk", flat=True)
    ) if operator_ids else set()
    unauthorized = sorted({
        code
        for who, answers in needed.items()
        for code, rank in answers.items()
        if not _may_vouch(who, code, rank, facts, operators)
    })
    if unauthorized:
        raise AccessValidationError(
            "unauthorized_pending_grant",
            "Cannot activate: the person who raised these permissions no longer has the "
            f"authority to: {', '.join(unauthorized)}. An Admin must approve the member's "
            "access as it is (approve_pending_access), or change it, first.",
        )


def pending_access_version(target):
    """
    The version of a member's access history: the sequence number of its latest
    change-log entry (0 if none), as a bare number. Not locked: it is only
    meaningful as the value to compare later, under the lock. To review a history
    use ``review_pending_access``, which returns the version and the history from
    one query; a version read in a separate call can straddle a change.
    """
    return _latest_sequence(getattr(target, "pk", target))


@dataclass(frozen=True)
class ReviewEntry:
    """One audit entry as an Admin reviews it. ``sequence`` is None for older, unordered rows."""

    id: object
    sequence: object
    kind: str
    permission: object  # the permission code, or None
    old_value: str
    new_value: str
    source: str
    actor_id: object
    operator_id: object
    created_at: object


@dataclass(frozen=True)
class PendingAccessReview:
    """
    What an Admin reviews before approving, and the version to hand back. Both come
    from ONE query, so they are the same snapshot: ``version`` is the highest
    ``sequence`` among ``entries`` (0 if none are ordered), never a number from a
    different moment. ``entries`` run oldest first: unordered legacy rows first
    (by time), then by sequence.
    """

    version: int
    entries: tuple


def review_pending_access(company_id, target):
    """
    The history of a never-activated member and its version, from one statement
    (one snapshot under READ COMMITTED), for use with ``approve_pending_access``.

    Take the version from here, not from a separate ``pending_access_version``
    call: two reads can straddle a change. Takes no lock, so it never blocks a
    writer; anything committed after the statement makes the approval stale, which
    is the point of the version. Scoped to ``company_id``: a member of another
    company is ``target_not_found``, and no other company's rows are read.
    """
    target_id = getattr(target, "pk", target)
    rows = list(
        AccessChangeLog.objects.filter(company_id=company_id, target_id=target_id)
        .order_by(F("sequence").asc(nulls_first=True), "created_at", "pk")
        .values_list(
            "pk", "sequence", "kind", "permission__code", "old_value", "new_value",
            "source", "actor_id", "operator_id", "created_at",
        )
    )
    if not rows and not CompanyMembership.objects.filter(
        pk=target_id, company_id=company_id
    ).exists():
        raise AccessValidationError("target_not_found", "No such membership in this company.")
    entries = tuple(ReviewEntry(*row) for row in rows)
    version = max((e.sequence for e in entries if e.sequence is not None), default=0)
    return PendingAccessReview(version, entries)


def _latest_sequence(target_id):
    latest = AccessChangeLog.objects.filter(target_id=target_id).aggregate(m=Max("sequence"))["m"]
    return latest or 0


@retry_on_deadlock
def approve_pending_access(actor, target, expected_sequence):
    """
    An Admin vouches for a never-activated member's access exactly as stored
    (level and overrides). It is recorded in the change log and the check at
    activation restarts from it. Needed when the record cannot be verified or its
    makers have lost their authority; the Admin may instead change the access
    through the usual services. The approving Admin must still be an active
    Admin at activation.

    ``expected_sequence`` is ``pending_access_version`` as of the history the
    Admin reviewed. If anything has been logged for the member since (a grant, a
    level change, another approval, a status change) the approval is refused
    with ``stale_approval`` and the Admin must review again, so an approval can
    never cover a change nobody saw. The comparison happens under the company
    lock, in the same transaction that writes the approval.
    """
    if isinstance(expected_sequence, bool) or not isinstance(expected_sequence, int):
        raise TypeError("expected_sequence must be an int: see pending_access_version")
    with transaction.atomic():
        ctx = _open(actor, target)
        target = ctx.target
        _authorize(ctx, needs_admin=True)
        if target.joined_at is not None:
            raise AccessValidationError(
                "not_pending", "Only access that has never been active can be approved."
            )
        current = _latest_sequence(target.pk)
        if current != expected_sequence:
            raise AccessValidationError(
                "stale_approval",
                f"The access history changed after it was reviewed (reviewed up to "
                f"{expected_sequence}, now at {current}). Review it again before approving.",
            )
        rows = sorted(_override_rows(target.company_id, [target.pk])[target.pk])
        permissions = {
            p.code: p for p in Permission.objects.filter(code__in=[r[0] for r in rows])
        }
        kind = AccessChangeLog.Kind.APPROVED
        entries = [_log(ctx, kind, "", target.access_level)]
        for code, _, effect, value in rows:
            entries.append(
                _log(ctx, kind, "", _fmt((effect, value)), permission=permissions[code])
            )
        return AccessResult(True, tuple(entries))


@retry_on_deadlock
def record_membership_created(actor, target):
    """
    Record the starting point of a membership that was just created pending: its
    initial access level. Every creation path (Django admin, invitations ...)
    calls this right after inserting the row, in the same transaction if it can.

    It makes the baseline a fact instead of an inference, so that a membership
    created at any level activates without approval while nothing hides an
    unlogged change. It must be the member's first and only creation record, on a
    pending member that never activated, with nothing else logged yet; the actor
    must be an Admin or trusted. A creation at Admin level is the creator's act
    and is only vouched for while they remain an active Admin.
    A membership with no such record (older ones) is still handled by inference.
    """
    with transaction.atomic():
        ctx = _open(actor, target)
        target = ctx.target
        _authorize(ctx, needs_admin=True)
        if target.status != Status.PENDING or target.joined_at is not None:
            raise AccessValidationError(
                "not_new", "Only a pending membership that never activated has a start to record."
            )
        if AccessChangeLog.objects.filter(target_id=target.pk).exists():
            raise AccessValidationError(
                "not_new", "The membership already has history: its start cannot be recorded now."
            )
        return AccessResult(
            True, (_log(ctx, AccessChangeLog.Kind.CREATED, "", target.access_level),)
        )


def _assert_judgeable(changed_codes, current):
    """A non-Admin cannot clear a deny on a code the registry no longer has."""
    for code in changed_codes:
        old = current.get(code)
        if old and old[0] == "deny":
            try:
                registry.get_definition(code)
            except registry.UnknownPermission:
                raise AccessDenied(
                    "exceeds_grant_ceiling",
                    f"Only an Admin can change {code}: it is no longer in the permission registry.",
                ) from None


def _only_lowers_a_grant(code, old, new):
    """grant -> grant with a lower choice: access went down, nobody gave anything."""
    if not (old and new and old[0] == new[0] == "grant"):
        return False
    try:
        definition = registry.get_definition(code)
        return definition.rank(new[1]) < definition.rank(old[1])
    except (registry.UnknownPermission, ValueError):
        return False


def _assert_keeps_an_admin(target):
    """Call under the company lock, for a change that removes an active Admin."""
    others = (
        CompanyMembership.objects.filter(
            company_id=target.company_id, status=Status.ACTIVE, access_level=AccessLevel.ADMIN
        )
        .exclude(pk=target.pk)
        .exists()
    )
    if not others:
        raise AccessValidationError(
            "last_admin", "A company must keep at least one active Admin."
        )


def _is_active_admin(target):
    return target.status == Status.ACTIVE and target.access_level == AccessLevel.ADMIN


def _identity(ctx):
    """Who to record in a change log: the actor, operator and source."""
    actor_m = ctx.actor_membership if ctx.actor.source != actors.SYSTEM else None
    operator = (
        ctx.operator_user
        if ctx.actor.source == actors.DJANGO_ADMIN and ctx.actor_membership is None
        else None
    )
    return {"actor": actor_m, "operator": operator, "source": ctx.actor.source}


@dataclass(frozen=True)
class MemberChange:
    """What ``open_member_change`` hands back: the locked target and who to record as acting."""

    target: CompanyMembership
    actor: CompanyMembership | None  # the acting membership to record (None for system/operator)
    operator: User | None  # recorded only for an operator acting without a membership here
    source: str


def open_member_change(actor, target):
    """
    Lock and authorize a change ABOUT another member that is not stored here (Stage 11.1: job
    roles). Exactly the rules of an access change, from the same code: company row locked first,
    then the target, then the acting membership (``_open``); the actor's overrides re-read under
    that lock; then ``_authorize(needs_admin=False)``: nobody changes themselves (Admins
    included), only an Admin or a holder of ``team.manage_access`` changes others, only an Admin
    changes an Admin, operator and system actors are trusted.

    Writes nothing. Call inside ``transaction.atomic()``; the caller then takes any further
    locks it needs (after these) and writes. Raises AccessDenied / AccessValidationError.
    """
    ctx = _open(actor, target)
    if _limited(ctx):
        _read_overrides(ctx)  # refreshes ctx.actor_rows under the company lock
    _authorize(ctx, needs_admin=False)
    identity = _identity(ctx)
    return MemberChange(ctx.target, identity["actor"], identity["operator"], identity["source"])


def _log(ctx, kind, old="", new="", permission=None):
    # The next number for this target, in the same INSERT (no extra query). Safe
    # because every writer holds the company lock; a unique constraint backs it.
    last = (
        AccessChangeLog.objects.filter(target_id=ctx.target.pk)
        .order_by()
        .values("target_id")
        .annotate(last=Max("sequence"))
        .values("last")
    )
    return AccessChangeLog.objects.create(
        company_id=ctx.target.company_id,
        target=ctx.target,
        kind=kind,
        permission=permission,
        old_value=old,
        new_value=new,
        sequence=Coalesce(Subquery(last), Value(0)) + 1,
        **_identity(ctx),
    )


# --- access level ------------------------------------------------------------


@retry_on_deadlock
def change_access_level(actor, target, new_level):
    with transaction.atomic():
        ctx = _open(actor, target)
        target = ctx.target
        # A level change takes no permission locks, so a limited actor's check
        # and ceiling must come from this one read.
        rows = _read_overrides(ctx) if _limited(ctx) else None
        _authorize(ctx, needs_admin=False)
        if target.status == Status.REMOVED:
            raise AccessValidationError("target_removed", "The membership was removed.")
        if new_level not in AccessLevel.values:
            raise AccessValidationError("invalid_access_level", "Unknown access level.")
        if new_level == target.access_level:
            return AccessResult(False)
        if (
            new_level == AccessLevel.ADMIN
            and not ctx.trusted
            and ctx.actor_membership.access_level != AccessLevel.ADMIN
        ):
            raise AccessDenied("only_admin_creates_admin", "Only an Admin can create an Admin.")
        if _is_active_admin(target) and new_level != AccessLevel.ADMIN:
            _assert_keeps_an_admin(target)

        if rows is None:
            rows = _read_overrides(ctx)  # overrides are kept across level changes
        # Active or pending (removed was refused above): compare what they hold
        # or would hold once active.
        rows = _latent(rows)
        _assert_ceiling(
            ctx,
            resolver.resolve_values(target.access_level, True, rows),
            resolver.resolve_values(new_level, True, rows),
        )

        old = target.access_level
        target.access_level = new_level
        target.save(update_fields=["access_level", "updated_at"])
        entry = _log(ctx, AccessChangeLog.Kind.ACCESS_LEVEL, old, new_level)
        return AccessResult(True, (entry,))


@retry_on_deadlock
def change_member_access_level(actor, company_id, membership_id, new_level):
    """
    ``change_access_level`` for the company API (Stage 11.2): the target must be an ACTIVE
    membership of an ACTIVE account of ``company_id`` (the members list's people), else
    ``member_not_found``, checked before any lock and again under the company lock, so a removal
    committed meanwhile is seen. Then exactly ``change_access_level`` (its rules, lock order,
    ceiling and audit entry). Returns ``(target, AccessResult)``.

    The company row is locked here first, as ``_open`` does next in the same transaction, so the
    lock order is unchanged. The target's account is read, not locked (as for job roles).
    """
    def listed():
        return CompanyMembership.objects.filter(
            pk=membership_id, company_id=company_id, status=Status.ACTIVE, user__is_active=True
        ).first()

    with transaction.atomic():
        if listed() is None:
            raise AccessValidationError("member_not_found", "No such member.")
        Company.objects.select_for_update(no_key=True).get(pk=company_id)
        target = listed()
        if target is None:
            raise AccessValidationError("member_not_found", "No such member.")
        result = change_access_level(actor, target, new_level)
        return CompanyMembership.objects.get(pk=target.pk), result


# --- membership status -------------------------------------------------------


@retry_on_deadlock
def set_membership_status(actor, target, new_status):
    with transaction.atomic():
        ctx = _open(actor, target)
        target = ctx.target
        _authorize(ctx, needs_admin=True)
        if new_status not in Status.values:
            raise AccessValidationError("invalid_status", "Unknown status.")
        if new_status == target.status:
            return AccessResult(False)
        if new_status not in TRANSITIONS[target.status]:
            raise AccessValidationError(
                "invalid_transition", f"Cannot go from {target.status} to {new_status}."
            )
        if _is_active_admin(target) and new_status != Status.ACTIVE:
            _assert_keeps_an_admin(target)
        # joined_at is empty until the first activation, so pending -> removed ->
        # active is checked too. Former members keep their access as before.
        if new_status == Status.ACTIVE and target.joined_at is None:
            _assert_pending_access_authorized(target)

        old = target.status
        target.status = new_status
        fields = ["status", "updated_at"]
        if new_status == Status.ACTIVE and target.joined_at is None:
            # First activation only: reactivation never overwrites it.
            target.joined_at = timezone.now()
            fields.append("joined_at")
        target.save(update_fields=fields)
        # Job-role assignments and permission overrides are deliberately kept.
        # Team links are not: removal from the company takes the person off
        # their teams, in this transaction (a team may be left empty).
        if new_status == Status.REMOVED:
            unlink_membership(target, **_identity(ctx))
        entry = _log(ctx, AccessChangeLog.Kind.STATUS, old, new_status)
        return AccessResult(True, (entry,))


# --- permission overrides ----------------------------------------------------


def _fmt(spec):
    if spec is None:
        return ""
    return spec[0] if not spec[1] else f"{spec[0]}:{spec[1]}"


def _lock_permissions(codes):
    """
    {code: Permission} for those codes that are in the catalog, share-locked in
    code order until the transaction ends. Under READ COMMITTED a row that a
    concurrent transaction was changing is returned as that transaction
    committed it. Call inside atomic().

    FOR SHARE, not FOR KEY SHARE: the weaker lock lets a plain UPDATE of
    ``is_active`` or ``choices`` through. Django has no share mode, hence the
    SQL; other databases (the SQLite test run) get an unlocked read.
    """
    codes = sorted(codes)
    if not codes:
        return {}
    if connection.vendor == "postgresql":
        qn = connection.ops.quote_name
        rows = Permission.objects.raw(
            f"SELECT * FROM {qn(Permission._meta.db_table)} "
            f"WHERE {qn('code')} = ANY(%s) ORDER BY {qn('code')} FOR SHARE",
            [codes],
        )
    else:
        rows = Permission.objects.filter(code__in=codes).order_by("code")
    return {p.code: p for p in rows}


def _check_override(definition, row, effect, value, access_level):
    """
    The override must be allowed by BOTH the registry and the locked catalog
    row; they differ while a process is older than the last sync.
    """
    code = definition.code
    if not row.is_active:
        raise AccessValidationError("permission_retired", f"{code} is retired.")
    try:
        definition.validate_override(effect, value)
    except ValueError as exc:
        raise AccessValidationError("invalid_override_value", str(exc)) from None
    if row.kind != definition.kind or (value and value not in row.choices):
        raise AccessValidationError(
            "invalid_override_value",
            f"{code} no longer accepts this override (the permission catalog differs).",
        )
    if effect == "grant":
        if definition.admin_only or row.admin_only:
            raise AccessValidationError(
                "permission_admin_only", f"{code} can only be held by Admins."
            )
        if access_level == AccessLevel.READ_ONLY and not (
            definition.read_only_safe and row.read_only_safe
        ):
            raise AccessValidationError(
                "read_only_clamp", f"Read Only members cannot be granted {code}."
            )


@retry_on_deadlock  # here, not on the public functions: their specs are read once
def _apply_overrides(actor, target, build_desired):
    """
    Core of every override write. ``build_desired(current)`` maps the current
    {code: (effect, value)} to the desired one; it runs under the company lock.
    """
    with transaction.atomic():
        ctx = _open(actor, target)
        target = ctx.target
        # Early refusal, before any override or permission row is locked. The
        # decision that counts is repeated below.
        if _limited(ctx):
            _read_overrides(ctx)
        _authorize(ctx, needs_admin=False)
        if target.status == Status.REMOVED:
            raise AccessValidationError("target_removed", "The membership was removed.")

        existing = {
            o.permission.code: o
            for o in MembershipPermission.objects.select_for_update(of=("self",))
            .select_related("permission")
            .filter(membership_id=target.pk)
        }
        current = {code: (o.effect, o.value) for code, o in existing.items()}
        desired = build_desired(dict(current))

        if target.access_level == AccessLevel.ADMIN and any(
            current.get(code) != value for code, value in desired.items()
        ):
            # Clearing leftover rows is still allowed (empty/unchanged desired).
            raise AccessValidationError(
                "admin_overrides_not_allowed", "Admins take no permission overrides."
            )

        changed_codes = sorted(
            c for c in {*current, *desired} if current.get(c) != desired.get(c)
        )
        # Cleared codes too: their audit rows reference the permission.
        locked = _lock_permissions(changed_codes)
        for code in changed_codes:
            new = desired.get(code)
            if new is None:
                continue  # clearing needs no content checks
            try:
                definition = registry.get_definition(code)
            except registry.UnknownPermission:
                raise AccessValidationError("unknown_permission", f"Unknown permission {code}.") from None
            row = locked.get(code)
            if row is None:
                raise AccessValidationError(
                    "permission_not_in_catalog",
                    f"{code} is not in the database catalog (run sync_permissions).",
                )
            _check_override(definition, row, *new, target.access_level)
        if not changed_codes:
            return AccessResult(False)

        # One read after the permission locks: authorize again on it, so the
        # permission check and the ceiling see the same catalog state.
        before_rows = _read_overrides(ctx)
        _authorize(ctx, needs_admin=False)
        if _limited(ctx):
            _assert_no_admin_only_grant(changed_codes, desired)
            _assert_judgeable(changed_codes, current)
        # Retired rows count as in force on both sides (``_latent``), so a sync
        # committing meanwhile cannot change the decision.
        before_rows = _latent(before_rows)
        after_rows = [(c, True, e, v) for c, (e, v) in desired.items()]
        _assert_ceiling(
            ctx,
            resolver.resolve_values(target.access_level, True, before_rows),
            resolver.resolve_values(target.access_level, True, after_rows),
        )

        granted_by = ctx.actor_membership if ctx.actor.source != actors.SYSTEM else None
        entries = []
        for code in changed_codes:
            old, new = current.get(code), desired.get(code)
            if new is None:
                existing[code].delete()
                row, kind = locked[code], AccessChangeLog.Kind.CLEARED
            elif old is None:
                row = locked[code]
                MembershipPermission(
                    membership=target, permission=row, effect=new[0], value=new[1],
                    granted_by=granted_by,
                ).save()
                kind = AccessChangeLog.Kind.GRANT if new[0] == "grant" else AccessChangeLog.Kind.DENY
            else:
                obj = existing[code]
                row = obj.permission = locked[code]
                if not _only_lowers_a_grant(code, old, new):
                    obj.granted_by = granted_by  # a reduction keeps its original grantor
                obj.effect, obj.value = new
                obj.save()
                kind = AccessChangeLog.Kind.GRANT if new[0] == "grant" else AccessChangeLog.Kind.DENY
            entries.append(_log(ctx, kind, _fmt(old), _fmt(new), permission=row))
        return AccessResult(True, tuple(entries))


def _to_map(specs):
    desired = {}
    for spec in specs:
        if spec.code in desired:
            raise AccessValidationError(
                "duplicate_permission", f"{spec.code} appears more than once."
            )
        desired[spec.code] = (spec.effect, spec.value)
    return desired


def set_permission_overrides(actor, target, specs):
    """Replace ALL of the target's overrides with ``specs`` (an iterable of OverrideSpec)."""
    desired = _to_map(specs)
    return _apply_overrides(actor, target, lambda current: desired)


def set_permission_override(actor, target, spec):
    """Set or change one override, leaving the others untouched."""
    one = _to_map([spec])

    def build(current):
        current.update(one)
        return current

    return _apply_overrides(actor, target, build)


def clear_permission_override(actor, target, code):
    """Remove one override (back to the baseline for that permission)."""

    def build(current):
        current.pop(code, None)
        return current

    return _apply_overrides(actor, target, build)


# --- one override of a listed member, for the company API (Stage 11.2, step 3) ----------------


def _listed_member(company_id, membership_id):
    return CompanyMembership.objects.filter(
        pk=membership_id, company_id=company_id, status=Status.ACTIVE, user__is_active=True
    ).first()


def _change_listed_member(company_id, membership_id, change):
    """
    Run ``change(target)`` for an ACTIVE membership of an ACTIVE account of ``company_id``, as
    ``change_member_access_level`` does: checked before any lock and again under the company lock
    (taken here first, as ``_open`` does next in the same transaction), else ``member_not_found``.
    Returns ``(fresh target, result)``. Call inside atomic().
    """
    if _listed_member(company_id, membership_id) is None:
        raise AccessValidationError("member_not_found", "No such member.")
    Company.objects.select_for_update(no_key=True).get(pk=company_id)
    target = _listed_member(company_id, membership_id)
    if target is None:
        raise AccessValidationError("member_not_found", "No such member.")
    result = change(target)
    return CompanyMembership.objects.get(pk=target.pk), result


@retry_on_deadlock
def set_member_permission_override(actor, company_id, membership_id, spec):
    """
    ``set_permission_override`` for the company API: one override of one listed member (see
    ``_change_listed_member``), with every rule of the override services (authorization re-read
    under the company and permission locks, ceiling, Admin-only grants, Read Only clamp, retired
    and unknown codes, one audit entry per real change). Returns ``(target, AccessResult)``.
    """
    with transaction.atomic():
        return _change_listed_member(
            company_id, membership_id, lambda target: set_permission_override(actor, target, spec)
        )


@retry_on_deadlock
def clear_member_permission_override(actor, company_id, membership_id, code):
    """
    ``clear_permission_override`` for the company API. ``code`` must be in the permission catalog
    (a retired permission's stored override can still be cleared), else ``unknown_permission``.
    Nothing stored for it: a no-op (no audit entry). Returns ``(target, AccessResult)``.
    """
    if not Permission.objects.filter(code=code).exists():
        raise AccessValidationError("unknown_permission", f"Unknown permission {code}.")
    with transaction.atomic():
        return _change_listed_member(
            company_id, membership_id, lambda target: clear_permission_override(actor, target, code)
        )
