"""
Stage 11.4 Phase 1 on PostgreSQL: ``availability_at`` against real timestamptz/date/time
columns. The SQLite suite covers the logic; this checks that PostgreSQL's types, the UTC
session time zone and date comparison give the same answers at the edges.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.services import set_membership_status
from apps.availability.services import availability_at

from ..support import hours, nine_to_five, settings_for, time_off

pytestmark = [pytest.mark.pg, pytest.mark.django_db]


def utc(*args):
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def m(world):
    world["c1"].timezone = "America/New_York"
    world["c1"].save(update_fields=["timezone"])
    world["user"].refresh_from_db()
    return world["user"]


def test_session_time_zone_is_utc():
    with connection.cursor() as cur:
        cur.execute("SHOW TIME ZONE")
        assert cur.fetchone()[0] == "UTC"


def test_local_midnight_and_inclusive_end(m):
    time_off(m, date(2027, 1, 4), date(2027, 1, 5))
    assert availability_at(m, utc(2027, 1, 4, 4, 59, 59)).accepts_new_leads is True
    assert availability_at(m, utc(2027, 1, 4, 5)).accepts_new_leads is False
    assert availability_at(m, utc(2027, 1, 6, 4, 59, 59)).accepts_new_leads is False
    assert availability_at(m, utc(2027, 1, 6, 5)).accepts_new_leads is True


def test_dst_boundaries(m):
    time_off(m, date(2027, 3, 14))
    time_off(m, date(2027, 11, 7))
    assert availability_at(m, utc(2027, 3, 15, 3, 59, 59)).accepts_new_leads is False  # 23:59:59 EDT
    assert availability_at(m, utc(2027, 3, 15, 4)).accepts_new_leads is True
    assert availability_at(m, utc(2027, 11, 8, 4, 59, 59)).accepts_new_leads is False  # 23:59:59 EST
    assert availability_at(m, utc(2027, 11, 8, 5)).accepts_new_leads is True


def test_zone_change_moves_existing_time_off(m):
    time_off(m, date(2027, 1, 5))
    instant = utc(2027, 1, 4, 20)
    assert availability_at(m, instant).accepts_new_leads is True
    settings_for(m, timezone="Asia/Karachi")
    assert availability_at(m, instant).accepts_new_leads is False


def test_overlaps_combine_and_cancelled_are_ignored(m):
    time_off(m, date(2027, 1, 4), date(2027, 1, 8), effect="no_new_leads")
    time_off(m, date(2027, 1, 6), date(2027, 1, 6), effect="no_appointments")
    time_off(m, date(2027, 1, 4), date(2027, 1, 8), effect="no_leads_no_appointments", cancelled=True)
    r = availability_at(m, utc(2027, 1, 6, 17))
    assert (r.accepts_new_leads, r.accepts_appointments, len(r.applicable_time_off)) == (False, False, 2)
    r = availability_at(m, utc(2027, 1, 7, 17))
    assert (r.accepts_new_leads, r.accepts_appointments) == (False, True)


def test_hours_edges_and_all_days_disabled(m):
    settings_for(m, use_own_hours=True)
    nine_to_five(m)
    assert availability_at(m, utc(2027, 1, 4, 14)).within_hours is True       # 09:00
    assert availability_at(m, utc(2027, 1, 4, 21, 59, 59)).within_hours is True
    assert availability_at(m, utc(2027, 1, 4, 22)).within_hours is False      # 17:00
    for d in range(5, 7):
        hours(m, d, enabled=False)
    assert availability_at(m, utc(2027, 1, 9, 17)).within_hours is False      # Saturday


@pytest.mark.parametrize("make", ["pending", "removed", "disabled"])
def test_non_active_members_are_not_answered(world, make):
    if make == "pending":
        member = world["member"](world["c1"], "p@example.com", "user", status="pending")
    elif make == "removed":
        member = world["user"]
        set_membership_status(Actor.system(), member, "removed")
    else:
        member = world["user"]
        member.user.is_active = False
        member.user.save(update_fields=["is_active"])
    with pytest.raises(AccessValidationError) as caught:
        availability_at(member, timezone.now())
    assert caught.value.code == "member_not_found"


def test_at_most_four_queries(m):
    settings_for(m, use_own_hours=True)
    nine_to_five(m)
    for i in range(5):
        time_off(m, date(2027, 1, 4), date(2027, 1, 4) + timedelta(days=i))
    with CaptureQueriesContext(connection) as queries:
        availability_at(m, utc(2027, 1, 4, 17))
    assert len(queries) <= 4
