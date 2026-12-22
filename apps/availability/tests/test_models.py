"""
Stage 11.4 Phase 1: the availability models and their constraints (SQLite and PostgreSQL).

The composite foreign keys and the append-only trigger exist only on PostgreSQL (tests/pg/);
here the model layer's own guards and the Django CheckConstraints are exercised.
"""

from datetime import date, time, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.access.models import AppendOnlyViolation
from apps.availability.models import (
    AvailabilityChangeLog,
    MemberAvailability,
    MemberTimeOff,
    MemberWorkingHours,
)

from .support import hours, settings_for, time_off

pytestmark = pytest.mark.django_db

D = date(2027, 1, 4)  # a Monday


def refused(call):
    with pytest.raises(IntegrityError), transaction.atomic():
        call()


# --- company scoping ------------------------------------------------------------------------


def test_company_is_filled_in_from_the_membership(world):
    a = settings_for(world["user"])
    w = hours(world["user"], 0, time(9), time(17))
    t = time_off(world["user"], D)
    assert a.company_id == w.company_id == t.company_id == world["c1"].pk


@pytest.mark.parametrize("build", [
    lambda m, c: MemberAvailability(company=c, membership=m),
    lambda m, c: MemberWorkingHours(company=c, membership=m, weekday=0),
    lambda m, c: MemberTimeOff(company=c, membership=m, starts_on=D, ends_on=D, effect="no_new_leads"),
])
def test_a_row_for_another_companys_member_is_refused(world, build):
    with pytest.raises(ValidationError) as caught:
        build(world["user"], world["c2"]).save()
    assert caught.value.code == "cross_company"
    assert not MemberAvailability.objects.exists()
    assert not MemberWorkingHours.objects.exists()
    assert not MemberTimeOff.objects.exists()


def test_the_log_refuses_an_actor_or_time_off_from_another_company(world):
    other_off = time_off(world["other"], D)
    with pytest.raises(ValidationError):
        AvailabilityChangeLog(
            target=world["user"], kind="went_unavailable", source="api", actor=world["other"],
        ).save()
    with pytest.raises(ValidationError):
        AvailabilityChangeLog(
            target=world["user"], kind="time_off_created", source="system", time_off=other_off,
        ).save()
    assert not AvailabilityChangeLog.objects.exists()


# --- MemberAvailability ---------------------------------------------------------------------


def test_one_settings_row_per_membership(world):
    settings_for(world["user"])
    refused(lambda: settings_for(world["user"]))


def test_defaults(world):
    a = settings_for(world["user"])
    assert (a.use_own_hours, a.timezone, a.unavailable_since) == (False, "", None)


@pytest.mark.parametrize("value,ok", [
    ("", True), ("America/New_York", True), ("UTC", True),
    ("Mars/Olympus", False), ("not a zone", False), (" UTC", False),
])
def test_timezone_validator(world, value, ok):
    a = MemberAvailability(membership=world["user"], company=world["c1"], timezone=value)
    if ok:
        a.full_clean()
    else:
        with pytest.raises(ValidationError) as caught:
            a.full_clean()
        assert "timezone" in caught.value.error_dict


def test_a_padded_timezone_is_refused_by_the_database(world):
    refused(lambda: settings_for(world["user"], timezone=" UTC"))


# --- MemberWorkingHours ---------------------------------------------------------------------


def test_one_row_per_weekday(world):
    hours(world["user"], 2, time(9), time(17))
    refused(lambda: hours(world["user"], 2, time(10), time(12)))
    hours(world["admin"], 2, time(9), time(17))  # another member's Wednesday is fine


@pytest.mark.parametrize("weekday", [7, 8, 100])
def test_weekday_must_be_0_to_6(world, weekday):
    refused(lambda: hours(world["user"], weekday, time(9), time(17)))


def test_every_weekday_0_to_6_is_accepted(world):
    for d in range(7):
        hours(world["user"], d, time(9), time(17))
    assert MemberWorkingHours.objects.filter(membership=world["user"]).count() == 7


def test_an_enabled_day_needs_both_times(world):
    refused(lambda: hours(world["user"], 0, time(9), None))
    refused(lambda: hours(world["user"], 1, None, time(17)))
    refused(lambda: hours(world["user"], 2, None, None))


@pytest.mark.parametrize("start,end", [(time(17), time(9)), (time(9), time(9)), (time(23), time(1))])
def test_start_must_be_before_end_no_overnight(world, start, end):
    refused(lambda: hours(world["user"], 0, start, end))
    refused(lambda: hours(world["user"], 1, start, end, enabled=False))


def test_a_disabled_day_keeps_its_saved_times_or_none(world):
    kept = hours(world["user"], 0, time(9), time(17), enabled=False)
    empty = hours(world["user"], 1, enabled=False)
    assert (kept.start_time, kept.end_time) == (time(9), time(17))
    assert (empty.start_time, empty.end_time) == (None, None)


def test_last_minute_interval_is_accepted(world):
    hours(world["user"], 0, time(0), time(23, 59, 59))


# --- MemberTimeOff --------------------------------------------------------------------------


def test_single_day_and_ranges(world):
    time_off(world["user"], D)
    time_off(world["user"], D, D + timedelta(days=13))


def test_end_before_start_is_refused(world):
    refused(lambda: time_off(world["user"], D, D - timedelta(days=1)))


@pytest.mark.parametrize("effect", ["no_leads_no_appointments", "no_appointments", "no_new_leads"])
def test_the_three_effects(world, effect):
    assert time_off(world["user"], D, effect=effect).effect == effect


@pytest.mark.parametrize("effect", ["", "vacation", "NO_NEW_LEADS", "unavailable"])
def test_unknown_effects_are_refused(world, effect):
    refused(lambda: time_off(world["user"], D, effect=effect))


def test_overlapping_and_identical_entries_are_accepted(world):
    time_off(world["user"], D, D + timedelta(days=5), effect="no_new_leads")
    time_off(world["user"], D + timedelta(days=2), D + timedelta(days=8), effect="no_appointments")
    time_off(world["user"], D, D + timedelta(days=5), effect="no_new_leads")
    assert MemberTimeOff.objects.filter(membership=world["user"]).count() == 3


def test_note_is_optional_and_at_most_500_characters(world):
    assert time_off(world["user"], D).note == ""
    entry = MemberTimeOff(membership=world["user"], company=world["c1"], starts_on=D, ends_on=D,
                          effect="no_new_leads", note="x" * 501)
    with pytest.raises(ValidationError):
        entry.full_clean()
    entry.note = "x" * 500
    entry.full_clean()


def test_cancelled_at_cannot_precede_creation(world):
    entry = time_off(world["user"], D)
    entry.cancelled_at = entry.created_at - timedelta(seconds=1)
    refused(entry.save)
    entry.cancelled_at = entry.created_at
    entry.save()


def test_there_is_no_status_field(world):
    """Soft cancellation is ``cancelled_at`` alone (decision B)."""
    names = {f.name for f in MemberTimeOff._meta.get_fields()}
    assert "status" not in names and "state" not in names


# --- AvailabilityChangeLog ------------------------------------------------------------------


def log(member, **fields):
    fields.setdefault("kind", "went_unavailable")
    fields.setdefault("source", "system")
    return AvailabilityChangeLog.objects.create(target=member, **fields)


def test_identity_combinations(world, django_user_model):
    operator = django_user_model.objects.create_superuser(email="op@example.com", password="pw-12345!x")
    log(world["user"], source="api", actor=world["admin"])
    log(world["user"], source="django_admin", actor=world["admin"])
    log(world["user"], source="django_admin", operator=operator)
    log(world["user"], source="system")
    refused(lambda: log(world["user"], source="api"))
    refused(lambda: log(world["user"], source="api", operator=operator))
    refused(lambda: log(world["user"], source="api", actor=world["admin"], operator=operator))
    refused(lambda: log(world["user"], source="system", actor=world["admin"]))
    refused(lambda: log(world["user"], source="django_admin"))
    refused(lambda: log(world["user"], source="robot"))


def test_kind_must_be_known(world):
    refused(lambda: log(world["user"], kind="deleted"))


def test_time_off_kinds_need_the_entry_and_the_others_must_not_have_one(world):
    entry = time_off(world["user"], D)
    for kind in ("time_off_created", "time_off_edited", "time_off_cancelled"):
        log(world["user"], kind=kind, time_off=entry)
        refused(lambda kind=kind: log(world["user"], kind=kind))
    for kind in ("went_unavailable", "back_available", "hours_changed", "timezone_changed"):
        log(world["user"], kind=kind)
        refused(lambda kind=kind: log(world["user"], kind=kind, time_off=entry))


def test_json_snapshots_round_trip(world):
    row = log(world["user"], kind="timezone_changed",
              old_value={"timezone": ""}, new_value={"timezone": "Asia/Karachi"})
    row = AvailabilityChangeLog.objects.get(pk=row.pk)
    assert (row.old_value, row.new_value) == ({"timezone": ""}, {"timezone": "Asia/Karachi"})


def test_the_log_is_append_only_through_the_orm(world):
    row = log(world["user"])
    with pytest.raises(AppendOnlyViolation):
        row.save()
    with pytest.raises(AppendOnlyViolation):
        row.delete()
    with pytest.raises(AppendOnlyViolation):
        AvailabilityChangeLog.objects.filter(pk=row.pk).update(kind="back_available")
    with pytest.raises(AppendOnlyViolation):
        AvailabilityChangeLog.objects.filter(pk=row.pk).delete()
    with pytest.raises(AppendOnlyViolation):
        AvailabilityChangeLog.objects.bulk_update([row], ["kind"])
    assert AvailabilityChangeLog.objects.get(pk=row.pk).kind == "went_unavailable"


def test_protected_references(world):
    """Members and entries named by the log, or with availability rows, cannot be deleted."""
    from django.db.models import ProtectedError

    entry = time_off(world["user"], D)
    log(world["user"], kind="time_off_created", time_off=entry)
    with pytest.raises(ProtectedError):
        entry.delete()
    with pytest.raises(ProtectedError):
        world["user"].delete()


def test_no_admin_registration():
    """Decision E: the four models are not in Django admin."""
    from django.contrib import admin

    for model in (MemberAvailability, MemberWorkingHours, MemberTimeOff, AvailabilityChangeLog):
        assert not admin.site.is_registered(model)


def test_unavailable_since_is_stored(world):
    now = timezone.now()
    assert settings_for(world["user"], unavailable_since=now).unavailable_since == now
