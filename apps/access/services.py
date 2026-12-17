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
  * a first activation is refused while a stored grant exceeds its grantor's
    current authority (``_assert_pending_grants_authorized``);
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
            CompanyMembership.objects.select_for_update().filter(pk=actor.membership_id).first()
        )
        if actor_membership is None or actor_membership.company_id != target.company_id:
            raise AccessDenied("cross_company", "Actor and target are in different companies.")
        if actor_membership.status != Status.ACTIVE:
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


def _assert_ceiling(ctx, before, after):
    """
    A non-Admin manager cannot raise anything above what they hold. Applied to
    the target's values before and after the change, so it covers grants,
    clearing a deny and access-level changes alike. Lowering is free.

    ``before``/``after`` are what the target holds, or for a pending member what
    they WOULD hold once active (resolve with ``active=True``): a pending
    member has no permissions, but what is stored takes effect on activation.
    """
    if not _limited(ctx):
        return
    mine = resolver.resolve_values(ctx.actor_membership.access_level, True, ctx.actor_rows)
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


def _granted_by_operator(target, permission_id, grantor_id, value):
    """
    True if a membership is recorded as grantor only because a platform operator
    working in Django admin holds it: they acted as operator, not as a member.
    Anything unclear is treated as the member's own grant.
    """
    sources = set(
        AccessChangeLog.objects.filter(
            company_id=target.company_id, target_id=target.pk, actor_id=grantor_id,
            permission_id=permission_id, kind=AccessChangeLog.Kind.GRANT,
            new_value=_fmt(("grant", value)),
        ).values_list("source", flat=True)
    )
    return sources == {actors.DJANGO_ADMIN}


def _assert_pending_grants_authorized(target):
    """
    Before a FIRST activation: every stored grant that would give the member
    something must still be within its grantor's authority today.

    A grant with no grantor came from the system or a platform operator and
    stands. A member's grant stands if they are an active Admin, or an active
    holder of team.manage_access who holds at least the granted value (and the
    permission is not Admin-grant-only). Retired grants count, because they
    would come back with the permission. Nothing is changed or deleted here.

    Call under the company lock: grants and grantors cannot change meanwhile.
    The grantors' overrides are read in one statement, so a catalog sync is
    seen entirely or not at all.
    """
    grants = list(
        MembershipPermission.objects.filter(
            company_id=target.company_id, membership_id=target.pk,
            effect=MembershipPermission.Effect.GRANT, granted_by__isnull=False,
        ).values_list("permission__code", "permission_id", "value", "granted_by_id")
    )
    if not grants:
        return
    grantor_ids = sorted({g[3] for g in grants})
    grantors = {
        m.pk: m
        for m in CompanyMembership.objects.filter(
            company_id=target.company_id, pk__in=grantor_ids
        )
    }
    held_rows = _override_rows(target.company_id, grantor_ids)
    plain = resolver.resolve_values(target.access_level, True)

    unauthorized = []
    for code, permission_id, value, grantor_id in grants:
        try:
            definition = registry.get_definition(code)
        except registry.UnknownPermission:
            definition = None  # cannot be judged: only an Admin's grant stands
        if definition is not None:
            granted = resolver.resolve_values(
                target.access_level, True, [(code, True, "grant", value)]
            )[code]
            if definition.rank(granted) <= definition.rank(plain[code]):
                continue  # gives nothing (baseline, clamped or Admin-only)
        if _granted_by_operator(target, permission_id, grantor_id, value):
            continue
        grantor = grantors[grantor_id]
        if grantor.status == Status.ACTIVE:
            if grantor.access_level == AccessLevel.ADMIN:
                continue
            mine = resolver.resolve_values(grantor.access_level, True, held_rows[grantor_id])
            if (
                definition is not None
                and not definition.admin_grant_only
                and mine["team.manage_access"]
                and definition.rank(mine[code]) >= definition.rank(granted)
            ):
                continue
        unauthorized.append(code)

    if unauthorized:
        raise AccessValidationError(
            "unauthorized_pending_grant",
            "Cannot activate: the person who granted these permissions may no longer "
            f"grant them: {', '.join(sorted(unauthorized))}. An Admin must clear them "
            "(and may grant them again) first.",
        )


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


def _log(ctx, kind, old="", new="", permission=None):
    return AccessChangeLog.objects.create(
        company_id=ctx.target.company_id,
        target=ctx.target,
        kind=kind,
        permission=permission,
        old_value=old,
        new_value=new,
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
        # active is checked too. Former members keep their overrides as before.
        if new_status == Status.ACTIVE and target.joined_at is None:
            _assert_pending_grants_authorized(target)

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
        # A retired row that stays keeps being ignored by the resolver. Rows that
        # stay are not locked, so take their state from the same read as
        # ``before_rows``: a sync committing meanwhile must not look like a gain.
        is_active = {code: active_flag for code, active_flag, _, _ in before_rows}
        is_active.update({code: row.is_active for code, row in locked.items()})
        after_rows = [(c, is_active.get(c, True), e, v) for c, (e, v) in desired.items()]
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
                obj.effect, obj.value, obj.granted_by = new[0], new[1], granted_by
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
