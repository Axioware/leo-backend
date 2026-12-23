"""
Stage 11.5a on PostgreSQL: ``availability_for`` against real date/time/timestamptz columns with
the session in UTC. The SQLite suite covers the logic; this checks that PostgreSQL's types, the
IN lists and the date window give the same answers as ``availability_at`` and the same number
of queries.
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone

from apps.accounts.models import CompanyMembership
from apps.availability.services import availability_at, availability_for

from ..support import hours, nine_to_five, settings_for, time_off

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

MON = date(2027, 1, 4)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def members(world):
    """Alpha in New York time, with members in zones from UTC-12 to UTC+14."""
    world["c1"].timezone = "America/New_York"
    world["c1"].save(update_fields=["timezone"])
    made = []
    for i, (zone, own, effect) in enumerate([
        ("", False, None),
        ("", True, "no_new_leads"),
        ("Pacific/Kiritimati", True, "no_leads_no_appointments"),
        ("Etc/GMT+12", False, "no_appointments"),
        ("Asia/Karachi", True, None),
    ]):
        m = world["member"](world["c1"], f"pg{i}@example.com", "user")
        settings_for(m, timezone=zone, use_own_hours=own, unavailable_since=timezone.now() if i == 4 else None)
        if own:
            nine_to_five(m, range(7))
        if effect:
            time_off(m, date(2027, 1, 3), MON + timedelta(days=1), effect=effect)
            time_off(m, MON + timedelta(days=1), effect="no_appointments")
        time_off(m, MON, effect="no_leads_no_appointments", cancelled=True)
        made.append(m)
    hours(made[0], 0, time(9), time(17))  # saved but use_own_hours is off
    return made + [world["admin"], world["user"]]


def test_session_time_zone_is_utc():
    with connection.cursor() as cur:
        cur.execute("SHOW TIME ZONE")
        assert cur.fetchone()[0] == "UTC"


@pytest.mark.parametrize("at", [
    utc(2027, 1, 4, 4, 59, 59), utc(2027, 1, 4, 5),  # New York midnight
    utc(2027, 1, 4, 11, 30),                         # local dates Jan 3, 4 and 5 at once
    utc(2027, 1, 4, 14), utc(2027, 1, 4, 22),        # inside and outside hours
    utc(2027, 1, 5, 9, 59, 59), utc(2027, 1, 5, 10), # Kiritimati midnight
    utc(2027, 3, 14, 7), utc(2027, 11, 8, 4, 59, 59),
])
def test_every_answer_equals_availability_at(world, members, at):
    batch = availability_for(world["c1"], members, at)
    assert batch == {m.pk: availability_at(m, at) for m in members}
    assert list(batch) == [m.pk for m in members]


def test_three_local_dates_in_one_window(world, members):
    batch = availability_for(world["c1"], members, utc(2027, 1, 4, 11, 30))
    assert {r.local_date for r in batch.values()} == {date(2027, 1, 3), MON, date(2027, 1, 5)}


def test_left_out_members_on_postgresql(world, members):
    pending = world["member"](world["c1"], "pending@example.com", "user", status="pending")
    result = availability_for(world["c1"], [pending, world["other"], *members], utc(2027, 1, 4, 12))
    assert list(result) == [m.pk for m in members]


@pytest.mark.parametrize("own_hours,expected", [(False, 3), (True, 4)])
def test_query_count_for_a_hundred_members(world, django_assert_num_queries, own_hours, expected):
    users = get_user_model().objects
    many = []
    for i in range(100):
        m = CompanyMembership.objects.create(
            company=world["c1"], user=users.create_user(email=f"bulk{i}@example.com", password=None),
            status="active", access_level="user", joined_at=timezone.now(),
        )
        settings_for(m, use_own_hours=own_hours and i == 0, timezone="Asia/Karachi" if i % 2 else "")
        time_off(m, MON, MON + timedelta(days=i % 3))
        many.append(m)
    nine_to_five(many[0])
    with django_assert_num_queries(expected):
        result = availability_for(world["c1"], many, utc(2027, 1, 4, 15))
    assert len(result) == 100
