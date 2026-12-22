"""Stage 11.4 Phase 1: the read services get_settings, effective_timezone and list_time_off."""

from datetime import date, time, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.availability import services
from apps.availability.models import MemberAvailability

from .support import hours, settings_for, time_off

pytestmark = pytest.mark.django_db

D = date(2027, 1, 4)


def test_settings_defaults_when_nothing_is_stored(world):
    s = services.get_settings(world["user"])
    assert (s.use_own_hours, s.timezone, s.unavailable_since) == (False, "", None)
    assert (s.effective_timezone, s.timezone_source) == ("UTC", "company")
    assert [d.weekday for d in s.working_hours] == list(range(7))
    assert all(not d.enabled and d.start_time is None for d in s.working_hours)
    assert not MemberAvailability.objects.exists()  # reading creates nothing


def test_settings_reflect_stored_rows(world):
    since = timezone.now()
    settings_for(world["user"], use_own_hours=True, timezone="Asia/Karachi", unavailable_since=since)
    hours(world["user"], 0, time(9), time(17))
    hours(world["user"], 3, time(8), time(12), enabled=False)
    s = services.get_settings(world["user"])
    assert (s.use_own_hours, s.timezone, s.unavailable_since) == (True, "Asia/Karachi", since)
    assert (s.effective_timezone, s.timezone_source) == ("Asia/Karachi", "member")
    week = {d.weekday: d for d in s.working_hours}
    assert (week[0].enabled, week[0].start_time, week[0].end_time) == (True, time(9), time(17))
    assert (week[3].enabled, week[3].start_time) == (False, time(8))  # saved hours preserved
    assert (week[5].enabled, week[5].start_time) == (False, None)     # never saved


def test_settings_never_show_another_members_hours(world):
    hours(world["admin"], 0, time(9), time(17))
    hours(world["other"], 1, time(9), time(17))
    assert not any(d.enabled for d in services.get_settings(world["user"]).working_hours)


def test_effective_timezone_chain(world):
    c1 = world["c1"]
    c1.timezone = "Europe/London"
    c1.save(update_fields=["timezone"])
    m = type(world["user"]).objects.select_related("company").get(pk=world["user"].pk)
    assert services.effective_timezone(m) == ("Europe/London", "company")
    a = settings_for(m, timezone="Asia/Tokyo")
    assert services.effective_timezone(m) == ("Asia/Tokyo", "member")
    MemberAvailability.objects.filter(pk=a.pk).update(timezone="Bad/Zone")
    assert services.effective_timezone(m) == ("Europe/London", "company")
    type(c1).objects.filter(pk=c1.pk).update(timezone="Also/Bad")
    m = type(m).objects.select_related("company").get(pk=m.pk)
    assert services.effective_timezone(m) == ("UTC", "utc_fallback")


def test_list_time_off_scoping_order_and_cancellation(world):
    later = time_off(world["user"], D + timedelta(days=10))
    first = time_off(world["user"], D, D + timedelta(days=2))
    cancelled = time_off(world["user"], D + timedelta(days=1), cancelled=True)
    time_off(world["admin"], D)
    time_off(world["other"], D)
    assert list(services.list_time_off(world["user"])) == [first, later]
    assert list(services.list_time_off(world["user"], include_cancelled=True)) == [first, cancelled, later]


@pytest.mark.parametrize("start,end,expected", [
    (D + timedelta(days=2), D + timedelta(days=2), ["a"]),   # last day of a, inclusive
    (D + timedelta(days=3), D + timedelta(days=9), []),
    (D + timedelta(days=3), D + timedelta(days=10), ["b"]),  # first day of b, inclusive
    (None, D, ["a"]),
    (D + timedelta(days=5), None, ["b"]),
    (None, None, ["a", "b"]),
])
def test_list_time_off_overlap_filter(world, start, end, expected):
    rows = {"a": time_off(world["user"], D, D + timedelta(days=2)),
            "b": time_off(world["user"], D + timedelta(days=10), D + timedelta(days=12))}
    got = list(services.list_time_off(world["user"], start=start, end=end))
    assert got == [rows[k] for k in expected]


def test_read_services_issue_a_fixed_number_of_queries(world):
    m = type(world["user"]).objects.select_related("company").get(pk=world["user"].pk)
    settings_for(m)
    for d in range(7):
        hours(m, d, time(9), time(17))
    with CaptureQueriesContext(connection) as q:
        services.get_settings(m)
    assert len(q) == 2
