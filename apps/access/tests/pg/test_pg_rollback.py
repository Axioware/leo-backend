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

from apps.access import catalog_sync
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
ACCESS_TABLES = {"access_permission", "access_membershippermission", "access_accesschangelog"}
ROLE_TABLES = {"accounts_jobrole", "accounts_membershipjobrole"}
# teams depends on accounts.0003, so reversing that reverses teams too.
TEAM_TABLES = {"teams_team", "teams_teammembership", "teams_teamchangelog"}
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
        ("access.0002_changelog_sequence_and_approval", True), ("access.0001_initial", True),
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
    assert applied("access") == ["0001_initial", ACCESS_2] and pending_forward() == []
    assert [count(t) for t in sorted(ACCESS_TABLES)] == [0, 0, 0]  # rollback destroys access data
    catalog_sync.sync()
    assert Permission.objects.filter(is_active=True).count() == 39


def test_rollback_and_reapply_accounts_0003_with_access_0001(seeded):
    assert not connection.in_atomic_block
    baseline = fingerprint()
    gone = ACCESS_TABLES | ROLE_TABLES | TEAM_TABLES
    unrelated = [t for t in table_names() if t not in gone and t != MEMBERSHIP]
    where = {"django_migrations": f"NOT (t.app IN ('access', 'teams') OR (t.app = 'accounts' AND t.name = '{ACCOUNTS_3}'))"}
    records = data_snapshot(unrelated, where=where)
    memberships = data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]})
    levels = dict(rows(f"SELECT access_level, count(*) FROM {MEMBERSHIP} GROUP BY 1"))
    assert levels == {"admin": 1, "user": 2, "read_only": 1}

    assert planned(("accounts", ACCOUNTS_2)) == [
        ("teams.0001_initial", True), (f"access.{ACCESS_2}", True),
        ("access.0001_initial", True), (f"accounts.{ACCOUNTS_3}", True),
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


def test_rollback_and_reapply_access_0002(seeded):
    """Only the sequence column and the approval kind go; everything else stays."""
    baseline = fingerprint()
    columns = lambda: {c[1] for c in fingerprint()["columns"] if c[0] == "access_accesschangelog"}
    constraint_names = lambda: {c[1] for c in fingerprint()["constraints"] if c[0] == "access_accesschangelog"}
    plan = [("access.0002_changelog_sequence_and_approval", True)]
    assert planned(("access", "0001_initial")) == plan
    others = [t for t in table_names() if t != "access_accesschangelog"]
    records = data_snapshot(others, where={"django_migrations": "t.name <> '%s'" % ACCESS_2})
    log = data_snapshot(["access_accesschangelog"], without_columns={"access_accesschangelog": ["sequence"]})
    assert "sequence" in columns() and count("access_accesschangelog") > 0
    try:
        output = guarded_migrate("access", "0001_initial")
        assert f"Unapplying access.{ACCESS_2}" in output
        assert "sequence" not in columns()
        assert "access_log_target_sequence_unique" not in constraint_names()
        assert data_snapshot(["access_accesschangelog"]) == log  # same rows without the column
        assert data_snapshot(others, where={"django_migrations": "t.name <> '%s'" % ACCESS_2}) == records
    finally:
        output = guarded_migrate("access")
    assert f"Applying access.{ACCESS_2}" in output
    fingerprint_after = fingerprint()
    assert fingerprint_after == baseline and pending_forward() == []
    assert data_snapshot(["access_accesschangelog"], without_columns={"access_accesschangelog": ["sequence"]}) == log
