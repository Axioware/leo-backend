"""
Keeps the ``access_permission`` catalog in step with ``apps.access.registry``.

Only ``manage.py sync_permissions`` calls this (never a migration, signal or
app start-up). Rules:

* Nothing is ever deleted. A code that left the registry is RETIRED
  (``is_active=False``); its overrides and audit rows stay untouched and are
  ignored by the resolver.
* A real sync builds its plan INSIDE ``transaction.atomic()`` after locking the
  existing catalog rows with ``SELECT ... FOR UPDATE``. A plan is never carried
  over from an earlier read, so every blocking condition is evaluated against
  the state the writes will actually see.
* ``check`` mode reads only: no lock, no transaction, no write.

Concurrency with the override services: a real sync locks every catalog row
FOR UPDATE; an override write locks the rows it writes FOR SHARE (see
``services._lock_permissions``). The two conflict, so:

* the sync waits for every writer already holding a row, and counts that
  writer's overrides (the count is a later statement in the same transaction);
* a writer arriving afterwards waits for the sync to commit, then validates
  against the rows as the sync left them (a retired permission is refused).

The writers' lock must be FOR SHARE: FOR KEY SHARE (all that a foreign-key check
takes) conflicts with the sync's FOR UPDATE but not with a plain UPDATE of
``is_active`` or ``choices``. Writers may join a row that the sync is already
waiting for, so a busy catalog can delay it.

Timeouts (PostgreSQL, real run only, transaction-local):

* ``lock_timeout`` = LOCK_TIMEOUT for the whole run. It limits EACH wait, and a
  statement that waits for several transactions restarts it every time.
* ``statement_timeout`` = STATEMENT_TIMEOUT for the row-locking statement only,
  which is what bounds the total wait for the catalog rows.

Either one raises SyncLockTimeout and nothing is written. With equal values the
statement timeout fires first on the locking statement, as its clock starts
earlier. There is no automatic retry.

Queries (per run, after the table-existence introspection):
  check: 1 read of the catalog + at most 1 aggregate over overrides.
  real : 1 locking read + at most 1 aggregate + at most 1 bulk INSERT
         + 1 UPDATE per changed row; PostgreSQL adds 6 for the two timeouts.
The aggregate is ONE ``GROUP BY permission_id`` query for all codes that need a
count, and is skipped when none does.
"""

import logging
from dataclasses import dataclass, field

from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connection, transaction
from django.db.models import Count

from apps.common.locks import local_lock_timeout, local_statement_timeout

from . import registry
from .models import MembershipPermission, Permission

logger = logging.getLogger("apps.access.catalog_sync")

# What the catalog stores. Baselines per access level and ``provisional`` live in
# code only and are never synced.
SYNCED_FIELDS = (
    "module", "action", "name", "description", "kind", "choices",
    "admin_only", "read_only_safe",
)
LIMITS = {"code": 100, "module": 50, "name": 150}
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "10s"  # for the row-locking statement only
LOCK_NOT_AVAILABLE = "55P03"  # SQLSTATE raised when lock_timeout expires
QUERY_CANCELED = "57014"  # SQLSTATE raised when statement_timeout expires

CREATE, UPDATE, RETIRE, REACTIVATE = "create", "update", "retire", "reactivate"
UNCHANGED, ALREADY_RETIRED = "unchanged", "already_retired"
DRIFT_KINDS = (CREATE, UPDATE, RETIRE, REACTIVATE)

# Blocking reasons.
DORMANT_OVERRIDES = "dormant_overrides"
INCOMPATIBLE_CHANGE = "incompatible_change"


class SyncInvalid(Exception):
    """The definitions cannot be synced; ``problems`` lists why."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = list(problems)


class SyncBlocked(Exception):
    """apply_plan() was given a plan that has blocking conditions."""


class SyncLockTimeout(OperationalError):
    """The locks were not granted in time; nothing was written."""


@dataclass
class Action:
    kind: str
    code: str
    changed: tuple = ()  # synced fields that differ
    overrides: int = 0  # override rows on this permission (when counted)
    blocked: str = ""  # blocking reason, "" when not blocked
    warnings: tuple = ()
    definition: object = None  # registry definition (create/update/reactivate)
    row: object = None  # existing Permission (update/retire/reactivate)


@dataclass
class Plan:
    actions: list = field(default_factory=list)

    def of(self, *kinds):
        return [a for a in self.actions if a.kind in kinds]

    @property
    def blocked(self):
        return [a for a in self.actions if a.blocked]

    @property
    def has_drift(self):
        return any(a.kind in DRIFT_KINDS for a in self.actions)

    def counts(self):
        out = {k: 0 for k in (CREATE, UPDATE, RETIRE, REACTIVATE, UNCHANGED, ALREADY_RETIRED)}
        for a in self.actions:
            out[a.kind] += 1
        return out


# --- validation ----------------------------------------------------------------


def validate_for_sync(definitions):
    """
    Everything that must hold before the database is touched: the registry's
    own rules (D1) plus the limits of the table columns.
    """
    problems = []
    try:
        registry.validate_definitions(definitions)
    except ImproperlyConfigured as exc:
        problems.append(str(exc))
    for d in definitions:
        for name, limit in LIMITS.items():
            if len(getattr(d, name)) > limit:
                problems.append(f"{d.code!r}: {name} is longer than {limit} characters")
        if d.action not in Permission.Action.values:
            problems.append(f"{d.code!r}: action {d.action!r} is not allowed by the model")
    if problems:
        raise SyncInvalid(problems)


def tables_ready():
    """False until the access migration has been applied (introspection only)."""
    needed = {Permission._meta.db_table, MembershipPermission._meta.db_table}
    return needed <= set(connection.introspection.table_names())


# --- choice compatibility (D3) ----------------------------------------------------


def choices_compatible(old_kind, old_choices, new_kind, new_choices):
    """
    True when existing override values keep their exact meaning: same kind, and
    the new choices are the old ones in the SAME ORDER with new values only
    appended at the end. Removal, reordering, insertion and renaming (which is a
    removal plus an insertion) are all incompatible.
    """
    old_choices, new_choices = list(old_choices), list(new_choices)
    if old_kind != new_kind:
        return False
    return new_choices[: len(old_choices)] == old_choices


# --- locking ----------------------------------------------------------------------


def _sqlstate(exc):
    return getattr(exc.__cause__, "sqlstate", None)


def _lock_timeout_error(limit):
    return SyncLockTimeout(
        f"Could not acquire the required locks within {limit}; nothing was "
        "changed. Another transaction (such as an override write or another sync) "
        "holds a lock the sync needs. Re-run the sync."
    )


def _lock_rows(queryset):
    """
    Evaluate the FOR UPDATE query under STATEMENT_TIMEOUT. 57014 is translated
    here only: from any other statement it is not a wait for these locks.
    """
    try:
        with local_statement_timeout(STATEMENT_TIMEOUT):
            return list(queryset)
    except OperationalError as exc:
        if _sqlstate(exc) != QUERY_CANCELED:
            raise
        raise _lock_timeout_error(STATEMENT_TIMEOUT) from exc


# --- planning --------------------------------------------------------------------


def _desired(definition):
    return {
        "module": definition.module,
        "action": definition.action,
        "name": definition.name,
        "description": definition.description,
        "kind": definition.kind,
        "choices": list(definition.choices),
        "admin_only": definition.admin_only,
        "read_only_safe": definition.read_only_safe,
    }


def _differences(row, desired):
    return tuple(
        f for f in SYNCED_FIELDS
        if (list(getattr(row, f)) if f == "choices" else getattr(row, f)) != desired[f]
    )


def _override_counts(permission_ids):
    """ONE aggregate query for all given permissions: {permission_id: count}."""
    if not permission_ids:
        return {}
    rows = (
        MembershipPermission.objects.filter(permission_id__in=permission_ids)
        .order_by()
        .values("permission_id")
        .annotate(n=Count("pk"))
    )
    return {r["permission_id"]: r["n"] for r in rows}


def build_plan(definitions=None, *, lock=False, allow_reactivate=False):
    """
    Compare the definitions with the catalog. ``lock=True`` (real sync) must be
    called inside ``transaction.atomic()``; it locks every existing catalog row.
    ``lock=False`` (check) performs reads only.
    """
    if definitions is None:
        definitions = registry.all_definitions()
    definitions = tuple(definitions)
    validate_for_sync(definitions)

    queryset = Permission.objects.order_by("code")
    if lock:
        # Plain FOR UPDATE: conflicts with the FOR SHARE that override writers
        # take, and with the FOR KEY SHARE of foreign-key checks.
        queryset = queryset.select_for_update()
    rows = {p.code: p for p in (_lock_rows(queryset) if lock else queryset)}

    actions, needs_count = [], set()
    by_code = {d.code: d for d in definitions}

    for code in sorted(by_code):
        d, row = by_code[code], rows.get(code)
        desired = _desired(d)
        if row is None:
            actions.append(Action(CREATE, code, changed=tuple(SYNCED_FIELDS), definition=d))
            continue
        diffs = _differences(row, desired)
        if not row.is_active:
            actions.append(Action(REACTIVATE, code, changed=diffs, definition=d, row=row))
            needs_count.add(row.pk)
        elif diffs:
            actions.append(Action(UPDATE, code, changed=diffs, definition=d, row=row))
            if {"kind", "choices", "admin_only", "read_only_safe"} & set(diffs):
                needs_count.add(row.pk)
        else:
            actions.append(Action(UNCHANGED, code, row=row))

    for code in sorted(set(rows) - set(by_code)):
        row = rows[code]
        if row.is_active:
            actions.append(Action(RETIRE, code, row=row))
            needs_count.add(row.pk)
        else:
            actions.append(Action(ALREADY_RETIRED, code, row=row))

    # One aggregate for every permission that needs a count, read AFTER the lock
    # (real sync) so no in-flight override insert can be missed.
    counts = _override_counts(needs_count)

    for a in actions:
        if a.row is None or a.row.pk not in needs_count:
            continue
        a.overrides = counts.get(a.row.pk, 0)
        if a.kind == REACTIVATE and a.overrides and not allow_reactivate:
            a.blocked = DORMANT_OVERRIDES
        if a.kind in (UPDATE, REACTIVATE) and a.overrides and (
            {"kind", "choices"} & set(a.changed)
        ):
            if not choices_compatible(
                a.row.kind, a.row.choices, a.definition.kind, a.definition.choices
            ):
                a.blocked = INCOMPATIBLE_CHANGE  # takes precedence in the report
        if a.kind in (UPDATE, REACTIVATE) and a.overrides:
            changed_rules = tuple(
                f for f in ("admin_only", "read_only_safe") if f in a.changed
            )
            if changed_rules:
                a.warnings = (
                    f"{', '.join(changed_rules)} changed; {a.overrides} existing "
                    "override(s) are re-evaluated by the resolver on every read",
                )
    return Plan(actions)


# --- applying --------------------------------------------------------------------


def apply_plan(plan):
    """Write a plan that was built under the lock in the same transaction."""
    if plan.blocked:
        raise SyncBlocked("The plan has blocking conditions.")
    creates = [Permission(code=a.code, is_active=True, **_desired(a.definition))
               for a in plan.of(CREATE)]
    if creates:
        Permission.objects.bulk_create(creates)  # one INSERT
    for a in plan.of(UPDATE, REACTIVATE):
        desired = _desired(a.definition)
        fields = list(a.changed)
        for name in fields:
            setattr(a.row, name, desired[name])
        if a.kind == REACTIVATE:
            a.row.is_active = True
            fields.append("is_active")
        a.row.save(update_fields=[*fields, "updated_at"])
    for a in plan.of(RETIRE):
        a.row.is_active = False
        a.row.save(update_fields=["is_active", "updated_at"])


def sync(definitions=None, *, allow_reactivate=False):
    """
    The real run: lock, rebuild the plan from the locked state, re-check every
    blocking condition, then write -- all in one transaction. Returns the plan
    (blocked plans are returned unapplied; nothing is written for them).
    Raises SyncLockTimeout when the locks are not granted in time.
    """
    try:
        with transaction.atomic(), local_lock_timeout(LOCK_TIMEOUT):
            plan = build_plan(definitions, lock=True, allow_reactivate=allow_reactivate)
            if not plan.blocked:
                apply_plan(plan)
    except OperationalError as exc:
        if _sqlstate(exc) != LOCK_NOT_AVAILABLE:
            raise
        raise _lock_timeout_error(LOCK_TIMEOUT) from exc
    if plan.blocked:
        return plan
    counts = plan.counts()
    if plan.has_drift:
        logger.info(
            "permission catalog synced: %s created, %s updated, %s retired, %s reactivated",
            counts[CREATE], counts[UPDATE], counts[RETIRE], counts[REACTIVATE],
        )
    return plan


def check(definitions=None, *, allow_reactivate=False):
    """Strictly read-only: no transaction, no lock, no write."""
    return build_plan(definitions, lock=False, allow_reactivate=allow_reactivate)
