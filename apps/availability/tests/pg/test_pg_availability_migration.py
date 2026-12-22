"""
Stage 11.4 Phase 1 on PostgreSQL: availability.0001 reverses and reapplies cleanly while its
audit log is empty, and refuses to reverse (changing nothing) while the log has rows.
Transactional test mode; every migrate is target-verified by ``guarded_migrate``.
"""

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError

from apps.access.tests.pg.pg_schema import (
    data_snapshot, fingerprint, guarded_migrate, pending_forward, planned, rows, table_names,
)
from apps.availability.models import AvailabilityChangeLog, MemberTimeOff

from ..support import hours, settings_for, time_off

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

TABLES = {
    "availability_memberavailability", "availability_memberworkinghours",
    "availability_membertimeoff", "availability_availabilitychangelog",
}
FUNCTION = "availability_availabilitychangelog_append_only"
SHAPE = ("columns", "constraints", "indexes", "triggers")


def applied():
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = 'availability' ORDER BY name")]


def test_the_migration_declares_exactly_its_dependencies():
    from django.conf import settings
    from django.db.migrations.loader import MigrationLoader

    migration = MigrationLoader(connection).disk_migrations[("availability", "0001_initial")]
    assert sorted(migration.dependencies) == sorted([
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
        (settings.AUTH_USER_MODEL.split(".")[0], "__first__"),
    ])


def test_reverse_and_reapply_while_the_log_is_empty(world):
    """Rows in the other three tables are dropped by design; nothing outside the app changes."""
    from datetime import date, time

    settings_for(world["user"], use_own_hours=True)
    hours(world["user"], 0, time(9), time(17))
    time_off(world["user"], date(2027, 1, 4))
    assert not connection.in_atomic_block and AvailabilityChangeLog.objects.count() == 0
    baseline = fingerprint()
    others = [t for t in table_names() if t not in TABLES]
    where = {"django_migrations": "t.app <> 'availability'"}
    records = data_snapshot(others, where=where)

    assert planned(("availability", None)) == [("availability.0001_initial", True)]
    try:
        output = guarded_migrate("availability", "zero")
        assert "Unapplying availability.0001_initial" in output
        assert table_names() == sorted(others)
        assert rows("SELECT count(*) FROM pg_proc WHERE proname = %s", [FUNCTION]) == [(0,)]
        assert shape_of(fingerprint()) == {k: [i for i in baseline[k] if i[0] not in TABLES] for k in SHAPE}
        assert data_snapshot(others, where=where) == records
        assert applied() == []
    finally:
        output = guarded_migrate()

    assert "Applying availability.0001_initial" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(others, where=where) == records
    assert applied() == ["0001_initial"]
    assert MemberTimeOff.objects.count() == 0  # documented: reversing drops availability data


def test_reverse_is_refused_while_the_log_has_rows(world):
    AvailabilityChangeLog.objects.create(target=world["user"], kind="went_unavailable", source="system")
    before = fingerprint()
    records = data_snapshot(table_names())
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("availability", "zero")
    assert "availability.0001" in str(refusal.value) and "1 availability audit row" in str(refusal.value)
    assert fingerprint() == before and data_snapshot(table_names()) == records
    assert applied() == ["0001_initial"] and pending_forward() == []


def shape_of(print_of):
    return {k: print_of[k] for k in SHAPE}
