"""
Stage 11.4 Phase 1 on PostgreSQL: what the DATABASE refuses, independently of the models.

Rows are written with raw SQL or ``save_base()`` / ``bulk_create`` (which skip the models' own
checks), so a refusal here comes from a composite foreign key, a check or unique constraint, or
the append-only trigger. Each statement runs in a savepoint; everything rolls back.
"""

from datetime import date, time

import pytest
from django.db import DataError, IntegrityError, connection, transaction
from django.utils import timezone

from apps.access.tests.pg.pg_schema import rows
from apps.availability.models import (
    AvailabilityChangeLog, MemberAvailability, MemberTimeOff, MemberWorkingHours,
)

from ..support import settings_for, time_off

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

MEMBERSHIP = "accounts_companymembership"
TIME_OFF = "availability_membertimeoff"
LOG = "availability_availabilitychangelog"
D = date(2027, 1, 4)

# name -> (table, columns, referenced table)
COMPOSITE = {
    "availability_ma_company_membership_fk": ("availability_memberavailability", ["company_id", "membership_id"], MEMBERSHIP),
    "availability_wh_company_membership_fk": ("availability_memberworkinghours", ["company_id", "membership_id"], MEMBERSHIP),
    "availability_to_company_membership_fk": (TIME_OFF, ["company_id", "membership_id"], MEMBERSHIP),
    "availability_log_company_target_fk": (LOG, ["company_id", "target_id"], MEMBERSHIP),
    "availability_log_company_actor_fk": (LOG, ["company_id", "actor_id"], MEMBERSHIP),
    "availability_log_company_time_off_fk": (LOG, ["company_id", "time_off_id"], TIME_OFF),
}


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        allowed = constraint if isinstance(constraint, tuple) else (constraint,)
        assert cause.diag.constraint_name in allowed, cause
    return cause


def sql(statement, params=()):
    with connection.cursor() as cur:
        cur.execute(statement, params)


# --- composite foreign keys -----------------------------------------------------------------


@pytest.mark.parametrize("name", list(COMPOSITE))
def test_composite_foreign_key_structure(name):
    table, columns, parent = COMPOSITE[name]
    found = rows(
        """
        SELECT k.contype::text, c.relname, r.relname, k.confmatchtype::text, k.condeferrable,
               k.convalidated, k.confdeltype::text, k.confupdtype::text,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_class r ON r.oid = k.confrelid WHERE k.conname = %s
        """,
        [name],
    )
    assert found == [("f", table, parent, "s", False, True, "a", "a", columns, ["company_id", "id"])]


def test_settings_hours_and_time_off_refuse_another_companys_member(world):
    c1, other = world["c1"], world["other"]
    now = timezone.now()  # save_base(raw=True) skips auto_now/auto_now_add
    refused("23503", "availability_ma_company_membership_fk",
            lambda: MemberAvailability(company=c1, membership=other,
                                       created_at=now, updated_at=now).save_base(raw=True))
    refused("23503", "availability_wh_company_membership_fk",
            lambda: MemberWorkingHours.objects.bulk_create([MemberWorkingHours(company=c1, membership=other, weekday=0)]))
    refused("23503", "availability_to_company_membership_fk",
            lambda: MemberTimeOff(company=c1, membership=other, starts_on=D, ends_on=D,
                                  effect="no_new_leads", created_at=now, updated_at=now).save_base(raw=True))
    assert not MemberAvailability.objects.exists() and not MemberTimeOff.objects.exists()


def test_the_log_refuses_a_target_actor_or_entry_of_another_company(world):
    mine, theirs = time_off(world["user"], D), time_off(world["other"], D)

    def insert(target, actor, entry, kind):
        sql(
            f'INSERT INTO "{LOG}" (id, company_id, target_id, actor_id, time_off_id, kind, source, created_at) '
            "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, 'api', now())",
            [world["c1"].pk, target.pk, actor.pk, getattr(entry, "pk", None), kind],
        )

    refused("23503", "availability_log_company_target_fk",
            lambda: insert(world["other"], world["admin"], None, "went_unavailable"))
    refused("23503", "availability_log_company_actor_fk",
            lambda: insert(world["user"], world["other"], None, "went_unavailable"))
    refused("23503", "availability_log_company_time_off_fk",
            lambda: insert(world["user"], world["admin"], theirs, "time_off_created"))
    insert(world["user"], world["admin"], mine, "time_off_created")  # the consistent row is accepted
    assert AvailabilityChangeLog.objects.count() == 1


# --- the append-only trigger ----------------------------------------------------------------


def test_trigger_structure():
    assert rows(
        "SELECT t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relname = %s AND NOT t.tgisinternal", [LOG],
    ) == [(
        "availability_availabilitychangelog_append_only_trg",
        "CREATE TRIGGER availability_availabilitychangelog_append_only_trg BEFORE DELETE OR UPDATE "
        "ON public.availability_availabilitychangelog FOR EACH ROW EXECUTE FUNCTION "
        "availability_availabilitychangelog_append_only()",
        "O",
    )]


def test_update_and_delete_are_refused_insert_is_accepted(world):
    row = AvailabilityChangeLog.objects.create(target=world["user"], kind="went_unavailable", source="system")
    for statement in (f"UPDATE \"{LOG}\" SET kind = 'back_available'", f'DELETE FROM "{LOG}"'):
        cause = refused("23000", None, lambda statement=statement: sql(statement))
        assert "is append-only" in str(cause)
    assert AvailabilityChangeLog.objects.get().pk == row.pk
    assert AvailabilityChangeLog.objects.get().kind == "went_unavailable"


def test_truncate_is_not_blocked_documented_limitation(world):
    """Row triggers do not fire on TRUNCATE (documented, as for the other audit logs)."""
    AvailabilityChangeLog.objects.create(target=world["user"], kind="went_unavailable", source="system")
    with transaction.atomic():
        sql("SET CONSTRAINTS ALL IMMEDIATE")  # run the pending deferred FK checks first
        sql(f'TRUNCATE "{LOG}"')
        assert AvailabilityChangeLog.objects.count() == 0
        transaction.set_rollback(True)
    assert AvailabilityChangeLog.objects.count() == 1


# --- check and unique constraints -----------------------------------------------------------


def test_working_hours_constraints(world):
    m, c = world["user"], world["c1"]

    def raw(**fields):
        MemberWorkingHours.objects.bulk_create([MemberWorkingHours(company=c, membership=m, **fields)])

    refused("23514", "availability_wh_weekday_valid", lambda: raw(weekday=7))
    refused("23514", "availability_wh_enabled_needs_times", lambda: raw(weekday=0, enabled=True, start_time=time(9)))
    refused("23514", "availability_wh_start_before_end",
            lambda: raw(weekday=0, enabled=True, start_time=time(22), end_time=time(2)))
    refused("23514", "availability_wh_start_before_end",
            lambda: raw(weekday=0, enabled=False, start_time=time(9), end_time=time(9)))
    raw(weekday=0, enabled=True, start_time=time(9), end_time=time(17))
    refused("23505", "availability_wh_membership_weekday_unique", lambda: raw(weekday=0))


def test_weekday_rejects_negative_values(world):
    refused("23514", None, lambda: sql(
        "INSERT INTO availability_memberworkinghours (id, company_id, membership_id, weekday, enabled) "
        "VALUES (gen_random_uuid(), %s, %s, -1, false)", [world["c1"].pk, world["user"].pk]))


def test_time_off_constraints(world):
    m, c = world["user"], world["c1"]

    def raw(**fields):
        fields = {"starts_on": D, "ends_on": D, "effect": "no_new_leads", **fields}
        MemberTimeOff.objects.bulk_create([MemberTimeOff(company=c, membership=m, **fields)])

    refused("23514", "availability_to_dates_ordered", lambda: raw(ends_on=date(2027, 1, 3)))
    refused("23514", "availability_to_effect_valid", lambda: raw(effect="vacation"))
    entry = time_off(m, D)
    refused("23514", "availability_to_cancelled_after_created", lambda: sql(
        f"UPDATE {TIME_OFF} SET cancelled_at = created_at - interval '1 second' WHERE id = %s", [entry.pk]))
    refused("23502", None, lambda: sql(f"UPDATE {TIME_OFF} SET note = NULL WHERE id = %s", [entry.pk]))
    with pytest.raises(DataError) as caught, transaction.atomic():  # varchar(500)
        sql(f"UPDATE {TIME_OFF} SET note = repeat('x', 501) WHERE id = %s", [entry.pk])
    assert caught.value.__cause__.sqlstate == "22001"
    sql(f"UPDATE {TIME_OFF} SET note = repeat('x', 500) WHERE id = %s", [entry.pk])


def test_overlapping_and_identical_time_off_is_accepted(world):
    for start, end, effect in ((D, date(2027, 1, 10), "no_new_leads"),
                               (date(2027, 1, 6), date(2027, 1, 12), "no_appointments"),
                               (D, date(2027, 1, 10), "no_new_leads")):
        time_off(world["user"], start, end, effect)
    assert MemberTimeOff.objects.filter(membership=world["user"]).count() == 3


def test_settings_constraints(world):
    settings_for(world["user"])
    refused("23505", None, lambda: MemberAvailability.objects.bulk_create(
        [MemberAvailability(company=world["c1"], membership=world["user"])]))
    refused("23514", "availability_ma_timezone_trimmed", lambda: MemberAvailability.objects.filter(
        membership=world["user"]).update(timezone="UTC "))


def test_log_constraints(world):
    def raw(**fields):
        AvailabilityChangeLog.objects.bulk_create([AvailabilityChangeLog(target=world["user"], company=world["c1"], **fields)])

    refused("23514", "availability_log_kind_valid", lambda: raw(kind="deleted", source="system"))
    # an unknown source also breaks the identity rule; PostgreSQL may name either check
    refused("23514", ("availability_log_source_valid", "availability_log_identity_valid"),
            lambda: raw(kind="went_unavailable", source="robot"))
    refused("23514", "availability_log_identity_valid", lambda: raw(kind="went_unavailable", source="api"))
    refused("23514", "availability_log_time_off_matches_kind", lambda: raw(kind="time_off_created", source="system"))


def test_timezone_columns_and_types():
    found = dict(rows(
        "SELECT table_name || '.' || column_name, data_type FROM information_schema.columns "
        "WHERE table_name LIKE 'availability_%%' AND column_name IN "
        "('unavailable_since', 'cancelled_at', 'created_at', 'starts_on', 'start_time', 'old_value')"
    ))
    assert found["availability_memberavailability.unavailable_since"] == "timestamp with time zone"
    assert found["availability_membertimeoff.cancelled_at"] == "timestamp with time zone"
    assert found["availability_membertimeoff.starts_on"] == "date"
    assert found["availability_memberworkinghours.start_time"] == "time without time zone"
    assert found["availability_availabilitychangelog.old_value"] == "jsonb"
