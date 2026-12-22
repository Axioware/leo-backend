"""
Stage 11.4 Phase 1: ``availability_at(membership, at)`` (SQLite and PostgreSQL).

  accepts_new_leads    = not Go unavailable and no time off blocking new leads
                         (working hours never matter)
  accepts_appointments = within_hours is not False and no time off blocking appointments
                         (Go unavailable never matters)
  within_hours         = None without personal hours; False on a missing/disabled day

Time off is a range of inclusive local dates in the CURRENT effective time zone.
"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.access.exceptions import AccessValidationError
from apps.access.services import set_membership_status
from apps.access.actors import Actor
from apps.availability.models import MemberAvailability
from apps.availability.services import availability_at

from .support import hours, nine_to_five, settings_for, time_off

pytestmark = pytest.mark.django_db

NY = ZoneInfo("America/New_York")
MON = date(2027, 1, 4)  # winter, New York is UTC-5


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def ny(*args):
    return datetime(*args, tzinfo=NY)


def at(member, when):
    return availability_at(member, when)


@pytest.fixture
def m(world):
    """A User in Alpha, whose company works in New York time."""
    world["c1"].timezone = "America/New_York"
    world["c1"].save(update_fields=["timezone"])
    member = world["user"]
    member.refresh_from_db()
    return member


# --- the truth table ------------------------------------------------------------------------

NOON = (2027, 1, 4, 12)


def test_defaults_with_no_rows(m):
    r = at(m, ny(*NOON))
    assert r.manually_unavailable is False
    assert r.applicable_time_off == ()
    assert r.within_hours is None
    assert (r.accepts_new_leads, r.accepts_appointments) == (True, True)
    assert (r.effective_timezone, r.timezone_source) == ("America/New_York", "company")
    assert (r.local_date, r.local_time) == (MON, time(12))
    assert r.membership_id == m.pk


@pytest.mark.parametrize("unavailable,effect,own_hours,in_hours,leads,appointments", [
    # unavailable, time-off effect, personal hours on, inside them -> leads, appointments
    (False, None, False, None, True, True),
    (True, None, False, None, False, True),            # Go unavailable: leads only
    (False, "no_new_leads", False, None, False, True),
    (False, "no_appointments", False, None, True, False),
    (False, "no_leads_no_appointments", False, None, False, False),
    (False, None, True, True, True, True),
    (False, None, True, False, True, False),           # outside hours: appointments only
    (True, None, True, False, False, False),
    (True, "no_appointments", True, True, False, False),
    (False, "no_new_leads", True, False, False, False),
])
def test_truth_table(m, unavailable, effect, own_hours, in_hours, leads, appointments):
    settings_for(m, use_own_hours=own_hours, unavailable_since=timezone.now() if unavailable else None)
    nine_to_five(m)
    if effect:
        time_off(m, MON, effect=effect)
    when = ny(2027, 1, 4, 12) if in_hours in (True, None) else ny(2027, 1, 4, 20)
    r = at(m, when)
    assert r.manually_unavailable is unavailable
    assert r.within_hours is in_hours
    assert (r.accepts_new_leads, r.accepts_appointments) == (leads, appointments)


def test_working_hours_never_affect_new_leads(m):
    settings_for(m, use_own_hours=True)
    for d in range(7):
        hours(m, d, enabled=False)
    r = at(m, ny(*NOON))
    assert r.within_hours is False
    assert r.accepts_new_leads is True and r.accepts_appointments is False


def test_go_unavailable_never_affects_appointments(m):
    settings_for(m, unavailable_since=timezone.now())
    assert at(m, ny(*NOON)).accepts_appointments is True


# --- working hours --------------------------------------------------------------------------


def test_own_hours_off_gives_none_even_with_saved_hours(m):
    settings_for(m, use_own_hours=False)
    nine_to_five(m)
    assert at(m, ny(2027, 1, 4, 20)).within_hours is None


def test_own_hours_on_with_no_rows_at_all_is_false(m):
    settings_for(m, use_own_hours=True)
    assert at(m, ny(*NOON)).within_hours is False


def test_all_seven_days_disabled_is_always_false(m):
    settings_for(m, use_own_hours=True)
    for d in range(7):
        hours(m, d, time(9), time(17), enabled=False)
    for day in range(4, 11):
        assert at(m, ny(2027, 1, day, 12)).within_hours is False


def test_missing_weekday_is_false(m):
    settings_for(m, use_own_hours=True)
    nine_to_five(m)  # Monday to Friday only
    assert at(m, ny(2027, 1, 9, 12)).within_hours is False  # Saturday


@pytest.mark.parametrize("hh,mm,ss,expected", [
    (8, 59, 59, False), (9, 0, 0, True), (16, 59, 59, True), (17, 0, 0, False),
])
def test_start_included_end_excluded(m, hh, mm, ss, expected):
    settings_for(m, use_own_hours=True)
    nine_to_five(m)
    assert at(m, ny(2027, 1, 4, hh, mm, ss)).within_hours is expected


def test_weekday_numbering_is_python_monday_zero(m):
    settings_for(m, use_own_hours=True)
    hours(m, 6, time(9), time(17))  # Sunday only
    assert at(m, ny(2027, 1, 10, 12)).within_hours is True  # 2027-01-10 is a Sunday
    assert at(m, ny(2027, 1, 4, 12)).within_hours is False


def test_hours_are_compared_in_the_members_local_time(m):
    settings_for(m, use_own_hours=True)
    nine_to_five(m)
    assert at(m, utc(2027, 1, 4, 14)).within_hours is True    # 09:00 New York
    assert at(m, utc(2027, 1, 4, 13, 59)).within_hours is False


# --- time off: inclusive local dates --------------------------------------------------------


def test_time_off_covers_both_end_dates_inclusive(m):
    time_off(m, MON, MON + timedelta(days=2))
    assert at(m, ny(2027, 1, 3, 23, 59, 59)).applicable_time_off == ()
    assert len(at(m, ny(2027, 1, 4, 0)).applicable_time_off) == 1
    assert len(at(m, ny(2027, 1, 6, 23, 59, 59)).applicable_time_off) == 1
    assert at(m, ny(2027, 1, 7, 0)).applicable_time_off == ()


def test_local_midnight_not_utc_midnight(m):
    """In winter New York midnight is 05:00 UTC."""
    time_off(m, MON)
    before, after = at(m, utc(2027, 1, 4, 4, 59, 59)), at(m, utc(2027, 1, 4, 5))
    assert before.local_date == date(2027, 1, 3) and before.accepts_new_leads is True
    assert after.local_date == MON and after.accepts_new_leads is False
    end_before, end_after = at(m, utc(2027, 1, 5, 4, 59, 59)), at(m, utc(2027, 1, 5, 5))
    assert end_before.accepts_new_leads is False and end_after.accepts_new_leads is True


def test_overlapping_entries_combine(m):
    a = time_off(m, MON, MON + timedelta(days=3), effect="no_new_leads")
    b = time_off(m, MON + timedelta(days=2), MON + timedelta(days=5), effect="no_appointments")
    first = at(m, ny(2027, 1, 4, 12))
    assert (first.accepts_new_leads, first.accepts_appointments) == (False, True)
    both = at(m, ny(2027, 1, 6, 12))
    assert (both.accepts_new_leads, both.accepts_appointments) == (False, False)
    assert [s.id for s in both.applicable_time_off] == [a.pk, b.pk]
    last = at(m, ny(2027, 1, 9, 12))
    assert (last.accepts_new_leads, last.accepts_appointments) == (True, False)


def test_cancelled_entries_are_ignored(m):
    time_off(m, MON, cancelled=True)
    r = at(m, ny(*NOON))
    assert r.applicable_time_off == () and r.accepts_new_leads is True


def test_another_members_time_off_does_not_apply(m, world):
    time_off(world["admin"], MON, effect="no_leads_no_appointments")
    assert at(m, ny(*NOON)).accepts_new_leads is True


def test_spans_carry_the_entry(m):
    entry = time_off(m, MON, MON + timedelta(days=1), effect="no_appointments")
    (span,) = at(m, ny(*NOON)).applicable_time_off
    assert (span.id, span.starts_on, span.ends_on, span.effect) == (
        entry.pk, MON, MON + timedelta(days=1), "no_appointments")


# --- time zones -----------------------------------------------------------------------------


def test_member_zone_wins_over_company(m):
    settings_for(m, timezone="Asia/Karachi")
    r = at(m, utc(2027, 1, 4, 20))  # 01:00 next day in Karachi
    assert (r.effective_timezone, r.timezone_source) == ("Asia/Karachi", "member")
    assert r.local_date == date(2027, 1, 5)


def test_changing_the_zone_moves_existing_time_off(m):
    """The same instant falls inside or outside a stored date depending on the CURRENT zone."""
    time_off(m, date(2027, 1, 5))
    instant = utc(2027, 1, 4, 20)  # 15:00 Jan 4 in New York, 01:00 Jan 5 in Karachi
    assert at(m, instant).accepts_new_leads is True
    settings_for(m, timezone="Asia/Karachi")
    assert at(m, instant).accepts_new_leads is False


def test_company_zone_change_applies_when_member_has_none(m, world):
    time_off(m, date(2027, 1, 5))
    instant = utc(2027, 1, 4, 20)
    assert at(m, instant).accepts_new_leads is True
    world["c1"].timezone = "Asia/Karachi"
    world["c1"].save(update_fields=["timezone"])
    assert at(m, instant).accepts_new_leads is False


def test_invalid_stored_member_zone_falls_back_to_company(m):
    settings_for(m)
    MemberAvailability.objects.filter(membership=m).update(timezone="Mars/Olympus")
    r = at(m, ny(*NOON))
    assert (r.effective_timezone, r.timezone_source) == ("America/New_York", "company")


def test_invalid_member_and_company_zones_fall_back_to_utc(m, world):
    settings_for(m)
    MemberAvailability.objects.filter(membership=m).update(timezone="Mars/Olympus")
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(timezone="Nowhere/At_All")
    r = at(m, utc(2027, 1, 4, 3))
    assert (r.effective_timezone, r.timezone_source) == ("UTC", "utc_fallback")
    assert (r.local_date, r.local_time) == (MON, time(3))


def test_empty_company_zone_falls_back_to_utc(m, world):
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(timezone="")
    assert at(m, utc(2027, 1, 4, 3)).timezone_source == "utc_fallback"


def test_any_aware_input_zone_gives_the_same_answer(m):
    time_off(m, MON)
    instant = utc(2027, 1, 4, 5)
    other = instant.astimezone(ZoneInfo("Asia/Tokyo"))
    assert at(m, instant).local_date == at(m, other).local_date == MON


# --- daylight saving (New York: 2027-03-14 spring forward, 2027-11-07 fall back) ------------


def test_spring_forward_day(m):
    settings_for(m, use_own_hours=True)
    hours(m, 6, time(1), time(4))  # Sunday 01:00-04:00; 02:00-03:00 does not exist that day
    time_off(m, date(2027, 3, 14), effect="no_new_leads")
    before = at(m, utc(2027, 3, 14, 6, 59, 59))  # 01:59:59 EST
    after = at(m, utc(2027, 3, 14, 7))           # 03:00 EDT
    assert (before.local_time, after.local_time) == (time(1, 59, 59), time(3))
    assert before.within_hours is True and after.within_hours is True
    assert at(m, utc(2027, 3, 14, 8)).within_hours is False  # 04:00 EDT
    # local midnight: 05:00 UTC before the change, the next midnight is 04:00 UTC (EDT)
    assert at(m, utc(2027, 3, 14, 4, 59, 59)).accepts_new_leads is True
    assert at(m, utc(2027, 3, 14, 5)).accepts_new_leads is False
    assert at(m, utc(2027, 3, 15, 3, 59, 59)).accepts_new_leads is False
    assert at(m, utc(2027, 3, 15, 4)).accepts_new_leads is True


def test_fall_back_day(m):
    settings_for(m, use_own_hours=True)
    hours(m, 6, time(1), time(2))  # Sunday 01:00-02:00 happens twice on 2027-11-07
    time_off(m, date(2027, 11, 7), effect="no_new_leads")
    first = at(m, utc(2027, 11, 7, 5, 30))   # 01:30 EDT
    second = at(m, utc(2027, 11, 7, 6, 30))  # 01:30 EST
    assert first.local_time == second.local_time == time(1, 30)
    assert first.within_hours is True and second.within_hours is True
    # local day 2027-11-07 runs 04:00 UTC to 05:00 UTC next day (25 hours)
    assert at(m, utc(2027, 11, 7, 3, 59, 59)).accepts_new_leads is True
    assert at(m, utc(2027, 11, 7, 4)).accepts_new_leads is False
    assert at(m, utc(2027, 11, 8, 4, 59, 59)).accepts_new_leads is False
    assert at(m, utc(2027, 11, 8, 5)).accepts_new_leads is True


# --- who can be asked about -----------------------------------------------------------------


def test_naive_datetime_is_refused(m):
    with pytest.raises(ValueError):
        availability_at(m, datetime(2027, 1, 4, 12))


def assert_not_found(member, when):
    with pytest.raises(AccessValidationError) as caught:
        availability_at(member, when)
    assert caught.value.code == "member_not_found"


def test_pending_member_is_not_answered(world):
    assert_not_found(world["member"](world["c1"], "p@example.com", "user", status="pending"), utc(*NOON))


def test_removed_member_is_not_answered(world):
    set_membership_status(Actor.system(), world["user"], "removed")
    assert_not_found(world["user"], utc(*NOON))


def test_disabled_account_is_not_answered(world):
    world["user"].user.is_active = False
    world["user"].user.save(update_fields=["is_active"])
    assert_not_found(world["user"], utc(*NOON))


def test_the_membership_is_re_read_not_trusted(world):
    """A stale in-memory object saying ``active`` does not help."""
    stale = world["user"]
    set_membership_status(Actor.system(), type(stale).objects.get(pk=stale.pk), "removed")
    assert stale.status == "active"
    assert_not_found(stale, utc(*NOON))


def test_suspended_company_is_still_answered(world):
    """Documented: availability_at does not look at suspension."""
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(status="suspended")
    assert availability_at(world["user"], utc(*NOON)).accepts_new_leads is True


# --- cost -----------------------------------------------------------------------------------


@pytest.mark.parametrize("own_hours", [False, True])
def test_at_most_four_queries(m, own_hours):
    settings_for(m, use_own_hours=own_hours, timezone="Asia/Karachi")
    nine_to_five(m)
    for i in range(5):
        time_off(m, MON, MON + timedelta(days=i))
    with CaptureQueriesContext(connection) as queries:
        availability_at(m, ny(*NOON))
    assert len(queries) <= 4, [q["sql"] for q in queries]
