"""
Stage 7.2: reverse migrations and reapply them, in transactional test mode (never
inside the test transaction wrapper). Seed rows are committed to the test
database only; pytest-django flushes it at teardown.

  A: reverse access.0001 only.
  B: reverse access.0001 and accounts.0003 (target accounts 0002).

The exact reverse plan is asserted before anything runs, the schema is migrated
forward again in ``finally``, and nothing unrelated may change.
"""

import pytest
from django.db import connection

from django.db.migrations.exceptions import IrreversibleError

from apps.access import catalog_sync, services
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, set_permission_override
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole
from apps.accounts.services import assign_job_role

from .pg_schema import (
    data_snapshot, fingerprint, guarded_migrate, pending_forward, planned, rows, table_names,
)

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

ACCOUNTS_2 = "0002_company_companymembership"
ACCOUNTS_3 = "0003_companymembership_access_level_jobrole_and_more"
ACCESS_2 = "0002_changelog_sequence_and_approval"
ACCESS_3 = "0003_approval_rollback_guard"
ACCESS_4 = "0004_changelog_created_kind"
ACCESS_TABLES = {"access_permission", "access_membershippermission", "access_accesschangelog"}
ROLE_TABLES = {"accounts_jobrole", "accounts_membershipjobrole"}
# teams depends on accounts.0003, so reversing that reverses teams too.
TEAM_TABLES = {"teams_team", "teams_teammembership", "teams_teamchangelog"}
# invitations depends on accounts.0003 as well, so reversing that reverses it too.
INVITATION_TABLES = {"invitations_invitation", "invitations_invitationjobrole"}
TEAM_FUNCTION = "teams_teamchangelog_append_only"
MEMBERSHIP = "accounts_companymembership"
SHAPE = ("columns", "constraints", "indexes", "triggers")


@pytest.fixture
def seeded(transactional_db, world):
    """Real services and the real catalog sync, committed."""
    role = JobRole.objects.create(company=world["c1"], name="Sales", slug="sales")
    assign_job_role(world["user"], role)
    set_permission_override(Actor.system(), world["user"], OverrideSpec("leads.delete", "grant"))
    change_access_level(Actor.system(), world["ro"], "user")
    change_access_level(Actor.system(), world["ro"], "read_only")
    for model in (CompanyMembership, JobRole, MembershipJobRole, Permission,
                  MembershipPermission, AccessChangeLog):
        assert model._default_manager.exists(), model
    return world


def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


def shape(print_of):
    return {k: print_of[k] for k in SHAPE}


def count(table):
    return rows(f'SELECT count(*) FROM "{table}"')[0][0]


def test_rollback_and_reapply_access_0001(seeded):
    assert not connection.in_atomic_block  # really transactional
    baseline = fingerprint()
    unrelated = [t for t in table_names() if t not in ACCESS_TABLES]
    where = {"django_migrations": "t.app <> 'access'"}
    records = data_snapshot(unrelated, where=where)
    assert records[MEMBERSHIP][0] == 4 and records["accounts_membershipjobrole"][0] == 1

    assert planned(("access", None)) == [
        (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True),
        (f"access.{ACCESS_2}", True), ("access.0001_initial", True),
    ]
    try:
        output = guarded_migrate("access", "zero")
        assert "Unapplying access.0001_initial" in output
        assert table_names() == sorted(unrelated)  # exactly the three tables are gone
        reduced = fingerprint()
        # Only the teams append-only trigger (another app) is left.
        assert [f[0] for f in reduced["functions"]] == [TEAM_FUNCTION]
        assert [t[0] for t in reduced["triggers"]] == ["teams_teamchangelog"]
        assert shape(reduced) == shape(fingerprint(exclude_tables=ACCESS_TABLES))
        assert shape(reduced) == {
            k: [i for i in baseline[k] if i[0] not in ACCESS_TABLES] for k in SHAPE
        }
        assert data_snapshot(unrelated, where=where) == records
        assert applied("access") == []
    finally:
        output = guarded_migrate("access")

    assert "Applying access.0001_initial" in output
    assert fingerprint() == baseline
    assert data_snapshot(unrelated, where=where) == records
    assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3, ACCESS_4]
    assert pending_forward() == []
    assert [count(t) for t in sorted(ACCESS_TABLES)] == [0, 0, 0]  # rollback destroys access data
    catalog_sync.sync()
    assert Permission.objects.filter(is_active=True).count() == 39


def test_rollback_and_reapply_accounts_0003_with_access_0001(seeded):
    assert not connection.in_atomic_block
    baseline = fingerprint()
    gone = ACCESS_TABLES | ROLE_TABLES | TEAM_TABLES | INVITATION_TABLES
    unrelated = [t for t in table_names() if t not in gone and t != MEMBERSHIP]
    where = {"django_migrations": f"NOT (t.app IN ('access', 'teams', 'invitations') OR (t.app = 'accounts' AND t.name = '{ACCOUNTS_3}'))"}
    records = data_snapshot(unrelated, where=where)
    memberships = data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]})
    levels = dict(rows(f"SELECT access_level, count(*) FROM {MEMBERSHIP} GROUP BY 1"))
    assert levels == {"admin": 1, "user": 2, "read_only": 1}

    assert planned(("accounts", ACCOUNTS_2)) == [
        ("teams.0001_initial", True), ("invitations.0001_initial", True),
        (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True),
        (f"access.{ACCESS_2}", True), ("access.0001_initial", True), (f"accounts.{ACCOUNTS_3}", True),
    ]
    try:
        output = guarded_migrate("accounts", "0002")
        assert f"Unapplying accounts.{ACCOUNTS_3}" in output
        assert "Unapplying access.0001_initial" in output
        assert table_names() == sorted([*unrelated, MEMBERSHIP])
        reduced = fingerprint()
        assert reduced["functions"] == [] and reduced["triggers"] == []
        # Unrelated tables keep their exact shape.
        keep = gone | {MEMBERSHIP}
        assert shape(fingerprint(exclude_tables=keep)) == {
            k: [i for i in baseline[k] if i[0] not in keep] for k in SHAPE
        }
        # The membership table loses only what accounts.0003 added.
        columns = {c[1] for c in reduced["columns"] if c[0] == MEMBERSHIP}
        assert columns == {c[1] for c in baseline["columns"] if c[0] == MEMBERSHIP} - {"access_level"}
        dropped = {c[1] for c in baseline["constraints"] if c[0] == MEMBERSHIP} - {
            c[1] for c in reduced["constraints"] if c[0] == MEMBERSHIP
        }
        assert dropped == {
            "accounts_membership_access_level_valid",
            "accounts_membership_company_id_unique",
            "accounts_companymembership_access_level_not_null",  # PG 18 names NOT NULLs
        }
        assert data_snapshot(unrelated, where=where) == records
        assert data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]}) == memberships
        assert applied("accounts") == ["0001_initial", ACCOUNTS_2] and applied("access") == []
    finally:
        output = guarded_migrate()

    assert f"Applying accounts.{ACCOUNTS_3}" in output and "Applying access.0001_initial" in output
    assert fingerprint() == baseline
    assert pending_forward() == []
    assert data_snapshot(unrelated, where=where) == records
    assert data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]}) == memberships
    # Documented data loss: the levels return as the migration default.
    assert dict(rows(f"SELECT access_level, count(*) FROM {MEMBERSHIP} GROUP BY 1")) == {"user": 4}
    assert [count(t) for t in sorted(gone)] == [0] * len(gone)


LOG = "access_accesschangelog"


def columns():
    return {c[1] for c in fingerprint()["columns"] if c[0] == LOG}


def constraint_names():
    return {c[1] for c in fingerprint()["constraints"] if c[0] == LOG}


def kinds():
    return dict(rows(f"SELECT kind, count(*) FROM {LOG} GROUP BY 1"))


def pending(world, email="pending@example.com"):
    return world["member"](world["c1"], email, "user", status="pending")


def add_approval(world):
    """An approval, as an Admin would make it (the system is trusted and needs no membership)."""
    target = pending(world, "approval@example.com")
    services.approve_pending_access(Actor.system(), target, services.pending_access_version(target))


def add_creation_record(world):
    services.record_membership_created(Actor.system(), pending(world, "created@example.com"))


def unchanged_by_a_refusal(world, target_migration, name, message):
    """The refusal changes nothing the refused step would have: rows, schema, records."""
    before = fingerprint()
    others = [t for t in table_names() if t != LOG]
    records = data_snapshot(others)
    log = data_snapshot([LOG])
    applied_before = applied("access")
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("access", target_migration)
    assert name in str(refusal.value) and message in str(refusal.value)
    assert fingerprint() == before
    assert data_snapshot(others) == records and data_snapshot([LOG]) == log
    assert applied("access") == applied_before


def test_rollback_of_access_0004_without_creation_records(seeded):
    """The "created" kind goes; every other audit row, with its sequence, stays."""
    baseline = fingerprint()
    log = data_snapshot([LOG])
    others = [t for t in table_names() if t != LOG]
    records = data_snapshot(others, where={"django_migrations": f"t.name <> '{ACCESS_4}'"})
    assert planned(("access", ACCESS_3)) == [(f"access.{ACCESS_4}", True)]
    assert "created" not in kinds()
    try:
        output = guarded_migrate("access", ACCESS_3)
        assert f"Unapplying access.{ACCESS_4}" in output
        assert data_snapshot([LOG]) == log  # not one audit row touched, sequence included
        assert data_snapshot(others, where={"django_migrations": f"t.name <> '{ACCESS_4}'"}) == records
        assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3]
    finally:
        guarded_migrate("access")
    assert fingerprint() == baseline and pending_forward() == [] and data_snapshot([LOG]) == log


def test_rollback_of_access_0004_is_refused_while_creation_records_exist(seeded):
    add_creation_record(seeded)
    assert kinds()["created"] == 1
    unchanged_by_a_refusal(seeded, ACCESS_3, "access.0004", "'created' audit row")
    assert kinds()["created"] == 1  # the record is still there


def test_rollback_of_access_0004_may_go_ahead_when_only_approvals_exist(seeded):
    """Approvals only matter to the older schema: stepping back to 0003 keeps them."""
    add_approval(seeded)
    log = data_snapshot([LOG])
    try:
        guarded_migrate("access", ACCESS_3)
        assert data_snapshot([LOG]) == log
    finally:
        guarded_migrate("access")
    assert data_snapshot([LOG]) == log and pending_forward() == []


def test_rollback_to_access_0001_without_approvals_drops_only_the_sequence(seeded):
    baseline = fingerprint()
    others = [t for t in table_names() if t != LOG]
    skip = f"t.name NOT IN ('{ACCESS_2}', '{ACCESS_3}', '{ACCESS_4}')"
    records = data_snapshot(others, where={"django_migrations": skip})
    log = data_snapshot([LOG], without_columns={LOG: ["sequence"]})
    assert "sequence" in columns() and count(LOG) > 0 and not {"approved", "created"} & set(kinds())
    assert planned(("access", "0001_initial")) == [
        (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True), (f"access.{ACCESS_2}", True),
    ]
    try:
        output = guarded_migrate("access", "0001_initial")
        for name in (ACCESS_4, ACCESS_3, ACCESS_2):
            assert f"Unapplying access.{name}" in output
        assert "sequence" not in columns()
        assert "access_log_target_sequence_unique" not in constraint_names()
        assert data_snapshot([LOG]) == log  # the same rows, minus the column
        assert data_snapshot(others, where={"django_migrations": skip}) == records
        assert applied("access") == ["0001_initial"]
    finally:
        guarded_migrate("access")
    assert fingerprint() == baseline and pending_forward() == []
    # Documented: the order numbers are gone for good, so these rows are unordered.
    assert rows(f"SELECT count(*) FROM {LOG} WHERE sequence IS NOT NULL")[0][0] == 0
    assert data_snapshot([LOG], without_columns={LOG: ["sequence"]}) == log


def test_rollback_to_access_0001_is_refused_while_approvals_exist(seeded):
    add_approval(seeded)
    approvals = kinds()["approved"]
    others = [t for t in table_names() if t != LOG]
    log = data_snapshot([LOG])
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("access", "0001_initial")
        assert "access.0002" in str(refusal.value) and "'approved' audit row" in str(refusal.value)
        # access.0004 had nothing to refuse and is its own transaction: it was undone;
        # 0003 refused before changing anything, so 0002 and 0003 are still applied.
        assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3]
        assert "sequence" in columns()
        assert data_snapshot([LOG]) == log and kinds()["approved"] == approvals
        assert data_snapshot(others)  # unrelated data untouched
    finally:
        guarded_migrate("access")
    assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3, ACCESS_4]
    assert pending_forward() == [] and data_snapshot([LOG]) == log and kinds()["approved"] == approvals


def test_rollback_to_access_0001_is_refused_while_creation_records_exist(seeded):
    add_creation_record(seeded)
    unchanged_by_a_refusal(seeded, "0001_initial", "access.0004", "'created' audit row")


def test_a_refusal_never_touches_the_append_only_trigger(seeded):
    add_approval(seeded)
    before = [t for t in fingerprint()["triggers"] if t[0] == LOG]
    try:
        with pytest.raises(IrreversibleError):
            guarded_migrate("access", "0001_initial")
    finally:
        guarded_migrate("access")
    assert [t for t in fingerprint()["triggers"] if t[0] == LOG] == before and before
