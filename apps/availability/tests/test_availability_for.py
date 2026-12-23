"""
Stage 11.5a: ``availability_for(company, memberships, at)``, the batch read (SQLite and PostgreSQL).

The contract is equivalence: for every member it answers, the value equals what
``availability_at(member, at)`` returns. The core test builds one company holding a member for
each Stage 11.4 case, asks both functions at many instants (hour edges, local versus UTC
midnight, daylight-saving days, zones fourteen hours apart) and compares whole dataclasses.

Then the batch-only rules: who is left out, duplicates, ordering, input forms, refusals, and a
fixed number of queries whatever the number of members.
"""

from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.services import set_membership_status
from apps.accounts.models import CompanyMembership
from apps.availability.models import MemberAvailability
from apps.availability.services import MAX_BATCH, availability_at, availability_for

from .support import hours, nine_to_five, settings_for, time_off

pytestmark = pytest.mark.django_db

NY = ZoneInfo("America/New_York")
MON = date(2027, 1, 4)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def ny(*args):
    return datetime(*args, tzinfo=NY)


# --- one member per Stage 11.4 case ---------------------------------------------------------


def _configure(world):
    """Members of Alpha (New York time), each one configuration. Returns them in input order."""
    c1 = world["c1"]
    c1.timezone = "America/New_York"
    c1.save(update_fields=["timezone"])
    new = iter(range(1000))

    def member():
        return world["member"](c1, f"case{next(new)}@example.com", "user")

    cases = []

    def case(m):
        cases.append(m)
        return m

    case(member())                                         # no settings row at all
    settings_for(case(member()))                           # a row with the defaults
    m = case(member()); settings_for(m, use_own_hours=False); nine_to_five(m)  # hours saved, off
    settings_for(case(member()), use_own_hours=True)       # own hours, no rows
    m = case(member()); settings_for(m, use_own_hours=True)
    for d in range(7):
        hours(m, d, time(9), time(17), enabled=False)      # all seven disabled
    m = case(member()); settings_for(m, use_own_hours=True); nine_to_five(m)  # weekend missing
    m = case(member()); settings_for(m, use_own_hours=True); nine_to_five(m)
    hours(m, 6, time(1), time(4))                          # Sunday 01:00-04:00 (DST days)
    time_off(case(member()), MON, effect="no_new_leads")
    time_off(case(member()), MON, MON + timedelta(days=2), effect="no_appointments")
    m = case(member())                                     # spans several days and the DST days
    time_off(m, date(2027, 1, 3), date(2027, 1, 6), effect="no_leads_no_appointments")
    time_off(m, date(2027, 3, 13), date(2027, 3, 15), effect="no_leads_no_appointments")
    time_off(m, date(2027, 11, 7), effect="no_new_leads")
    m = case(member())                                     # overlapping entries combine
    time_off(m, MON, MON + timedelta(days=3), effect="no_new_leads")
    time_off(m, MON + timedelta(days=1), MON + timedelta(days=5), effect="no_appointments")
    time_off(m, MON, effect="no_appointments")
    time_off(case(member()), MON, MON + timedelta(days=6), effect="no_leads_no_appointments", cancelled=True)
    settings_for(case(member()), unavailable_since=timezone.now())  # Go unavailable
    m = case(member())                                     # Go unavailable with time off and hours
    settings_for(m, unavailable_since=timezone.now(), use_own_hours=True); nine_to_five(m)
    time_off(m, MON, effect="no_appointments")
    m = case(member())                                     # member zone wins over the company's
    settings_for(m, timezone="Asia/Karachi", use_own_hours=True); nine_to_five(m)
    time_off(m, date(2027, 1, 5), effect="no_new_leads")
    m = case(member())                                     # UTC+14
    settings_for(m, timezone="Pacific/Kiritimati", use_own_hours=True); nine_to_five(m, range(7))
    time_off(m, date(2027, 1, 5), effect="no_leads_no_appointments")
    m = case(member())                                     # UTC-12
    settings_for(m, timezone="Etc/GMT+12", use_own_hours=True); hours(m, 6, time(0), time(23, 59))
    time_off(m, date(2027, 1, 3), effect="no_appointments")
    m = case(member())                                     # invalid stored zone: company's applies
    settings_for(m, use_own_hours=True); nine_to_five(m)
    MemberAvailability.objects.filter(membership=m).update(timezone="Mars/Olympus")
    time_off(m, MON, effect="no_new_leads")
    m = case(member())                                     # Tokyo, entries on both sides of MON
    settings_for(m, timezone="Asia/Tokyo")
    time_off(m, date(2027, 1, 3), effect="no_new_leads")
    time_off(m, date(2027, 1, 5), effect="no_appointments")
    cases += [world["admin"], world["user"], world["ro"]]  # untouched members of the fixture
    for m in cases:
        m.refresh_from_db()
    return cases


INSTANTS = [
    utc(2027, 1, 4, 12),                 # Monday, 07:00 New York
    ny(2027, 1, 4, 8, 59, 59), ny(2027, 1, 4, 9), ny(2027, 1, 4, 16, 59, 59), ny(2027, 1, 4, 17),
    utc(2027, 1, 4, 4, 59, 59), utc(2027, 1, 4, 5),  # New York midnight
    utc(2027, 1, 3, 23, 59, 59), utc(2027, 1, 4, 0),  # UTC midnight
    utc(2027, 1, 4, 11, 30),             # three local dates at once: Jan 3 (-12), Jan 4, Jan 5 (+14)
    utc(2027, 1, 9, 12),                 # Saturday
    utc(2027, 1, 10, 10, 30),            # Sunday in New York, Monday in Kiritimati
    utc(2027, 3, 14, 6, 59, 59), utc(2027, 3, 14, 7), utc(2027, 3, 15, 3, 59, 59),  # spring forward
    utc(2027, 11, 7, 5, 30), utc(2027, 11, 7, 6, 30), utc(2027, 11, 8, 4, 59, 59),  # fall back
    datetime(2027, 1, 5, 2, tzinfo=ZoneInfo("Asia/Tokyo")),  # input given in another zone
]


@pytest.fixture
def cases(world):
    return _configure(world)


def _one_by_one(members, at):
    return {m.pk: availability_at(m, at) for m in members}


@pytest.mark.parametrize("at", INSTANTS, ids=lambda t: t.isoformat())
def test_every_answer_equals_availability_at(world, cases, at):
    batch = availability_for(world["c1"], cases, at)
    assert batch == _one_by_one(cases, at)
    assert list(batch) == [m.pk for m in cases]


def test_the_matrix_exercises_every_branch(world, cases):
    """Guards the equivalence test itself: the cases really reach each outcome."""
    seen = set()
    for at in INSTANTS:
        for r in availability_for(world["c1"], cases, at).values():
            seen |= {
                ("within", r.within_hours), ("leads", r.accepts_new_leads),
                ("appointments", r.accepts_appointments), ("source", r.timezone_source),
                ("unavailable", r.manually_unavailable), ("spans", min(len(r.applicable_time_off), 2)),
            }
    assert seen >= {
        ("within", None), ("within", True), ("within", False),
        ("leads", True), ("leads", False), ("appointments", True), ("appointments", False),
        ("source", "member"), ("source", "company"),
        ("unavailable", True), ("spans", 0), ("spans", 1), ("spans", 2),
    }
    dates = {r.local_date for r in availability_for(world["c1"], cases, utc(2027, 1, 4, 11, 30)).values()}
    assert dates == {date(2027, 1, 3), MON, date(2027, 1, 5)}


@pytest.mark.parametrize("company_zone", ["Nowhere/At_All", ""])
@pytest.mark.parametrize("at", [utc(2027, 1, 4, 3), utc(2027, 1, 4, 14), utc(2027, 1, 4, 11, 30)])
def test_equivalence_when_the_company_zone_falls_back_to_utc(world, cases, company_zone, at):
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(timezone=company_zone)
    batch = availability_for(world["c1"].pk, cases, at)
    assert batch == _one_by_one(cases, at)
    assert "utc_fallback" in {r.timezone_source for r in batch.values()}


# --- who is answered ------------------------------------------------------------------------


def test_inactive_unknown_and_other_company_members_are_left_out(world):
    pending = world["member"](world["c1"], "p@example.com", "user", status="pending")
    removed = world["member"](world["c1"], "r@example.com", "user")
    set_membership_status(Actor.system(), removed, "removed")
    disabled = world["member"](world["c1"], "d@example.com", "user")
    disabled.user.is_active = False
    disabled.user.save(update_fields=["is_active"])
    asked = [world["admin"], pending, removed, disabled, uuid4(), world["other"], world["user"]]
    result = availability_for(world["c1"], asked, utc(2027, 1, 4, 12))
    assert list(result) == [world["admin"].pk, world["user"].pk]


def test_left_out_members_do_not_change_the_others(world):
    time_off(world["user"], MON, effect="no_new_leads")
    time_off(world["other"], MON, effect="no_appointments")  # another company, same day
    alone = availability_for(world["c1"], [world["user"]], utc(2027, 1, 4, 12))
    mixed = availability_for(world["c1"], [world["other"], uuid4(), world["user"]], utc(2027, 1, 4, 12))
    assert mixed == alone


def test_asking_the_wrong_company_answers_nobody(world):
    assert availability_for(world["c2"], [world["admin"], world["user"]], utc(2027, 1, 4, 12)) == {}
    assert list(availability_for(world["c2"], [world["other"]], utc(2027, 1, 4, 12))) == [world["other"].pk]


def test_stale_membership_objects_are_re_read(world):
    stale = world["user"]
    set_membership_status(Actor.system(), CompanyMembership.objects.get(pk=stale.pk), "removed")
    assert stale.status == "active"
    assert availability_for(world["c1"], [stale], utc(2027, 1, 4, 12)) == {}


def test_a_stale_company_object_does_not_decide_the_zone(world):
    company = world["c1"]
    assert company.timezone != "Asia/Karachi"
    type(company).objects.filter(pk=company.pk).update(timezone="Asia/Karachi")
    world["user"].refresh_from_db()
    r = availability_for(company, [world["user"]], utc(2027, 1, 4, 20))[world["user"].pk]
    assert (r.effective_timezone, r.local_date) == ("Asia/Karachi", date(2027, 1, 5))
    assert r == availability_at(world["user"], utc(2027, 1, 4, 20))


def test_suspended_company_is_still_answered(world):
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(status="suspended")
    assert list(availability_for(world["c1"], [world["user"]], utc(2027, 1, 4, 12))) == [world["user"].pk]


def test_one_members_time_off_never_reaches_another(world):
    time_off(world["admin"], MON, effect="no_leads_no_appointments")
    result = availability_for(world["c1"], [world["admin"], world["user"]], utc(2027, 1, 4, 17))
    assert result[world["admin"].pk].accepts_new_leads is False
    assert result[world["user"].pk].applicable_time_off == ()
    assert result[world["user"].pk].accepts_new_leads is True


# --- input forms, duplicates, order ---------------------------------------------------------


def test_instances_uuids_and_strings_are_interchangeable(world):
    a, u = world["admin"], world["user"]
    at = utc(2027, 1, 4, 12)
    expected = availability_for(world["c1"], [a, u], at)
    assert availability_for(world["c1"].pk, [a.pk, u.pk], at) == expected
    assert availability_for(str(world["c1"].pk), [str(a.pk), str(u.pk)], at) == expected
    assert availability_for(world["c1"], iter([a, str(u.pk)]), at) == expected  # any iterable


def test_duplicates_collapse_and_first_occurrence_sets_the_order(world):
    a, u, r = world["admin"], world["user"], world["ro"]
    result = availability_for(world["c1"], [u, a.pk, str(u.pk), r, a, u], utc(2027, 1, 4, 12))
    assert list(result) == [u.pk, a.pk, r.pk]


def test_values_carry_the_given_instant(world):
    at = datetime(2027, 1, 5, 2, tzinfo=ZoneInfo("Asia/Tokyo"))
    r = availability_for(world["c1"], [world["user"]], at)[world["user"].pk]
    assert r.at is at and r.membership_id == world["user"].pk


def test_empty_input_runs_no_query(world):
    with CaptureQueriesContext(connection) as queries:
        assert availability_for(world["c1"], [], utc(2027, 1, 4, 12)) == {}
        assert availability_for(world["c1"], iter(()), utc(2027, 1, 4, 12)) == {}
    assert len(queries) == 0


# --- refusals -------------------------------------------------------------------------------


def test_naive_datetime_is_refused(world):
    with pytest.raises(ValueError, match="aware"):
        availability_for(world["c1"], [world["user"]], datetime(2027, 1, 4, 12))


@pytest.mark.parametrize("bad", [123, None, "not-a-uuid", b"bytes", 1.5])
def test_an_element_that_is_not_a_membership_or_uuid_is_refused(world, bad):
    with pytest.raises(ValueError):
        availability_for(world["c1"], [world["user"], bad], utc(2027, 1, 4, 12))


def test_unsaved_instances_are_unknown_and_answer_nobody(world):
    """Their generated ids match no row, so they are left out like any unknown id."""
    at = utc(2027, 1, 4, 12)
    unsaved = CompanyMembership(company=world["c1"], user=world["user"].user)
    assert list(availability_for(world["c1"], [unsaved, world["user"]], at)) == [world["user"].pk]
    assert availability_for(type(world["c1"])(name="x", slug="x"), [world["user"]], at) == {}


@pytest.mark.parametrize("bad", [lambda w: str(w["user"].pk), lambda w: w["user"]])
def test_a_single_membership_instead_of_an_iterable_is_refused(world, bad):
    with pytest.raises(ValueError):
        availability_for(world["c1"], bad(world), utc(2027, 1, 4, 12))


@pytest.mark.parametrize("bad", [None, 7, "not-a-uuid", b"bytes"])
def test_a_bad_company_is_refused(world, bad):
    with pytest.raises(ValueError):
        availability_for(bad, [world["user"]], utc(2027, 1, 4, 12))


def test_more_than_max_batch_distinct_ids_is_refused_before_any_query(world):
    with CaptureQueriesContext(connection) as queries, pytest.raises(ValueError, match=str(MAX_BATCH)):
        availability_for(world["c1"], [uuid4() for _ in range(MAX_BATCH + 1)], utc(2027, 1, 4, 12))
    assert len(queries) == 0


def test_max_batch_distinct_ids_and_duplicates_beyond_it_are_accepted(world):
    ids = [uuid4() for _ in range(MAX_BATCH - 1)] + [world["user"].pk]
    result = availability_for(world["c1"], ids + ids, utc(2027, 1, 4, 12))  # 2000 items, 1000 distinct
    assert list(result) == [world["user"].pk]
    assert MAX_BATCH == 1000


# --- cost: the same number of queries for 1, 10 and 100 members -----------------------------


def _many(world, n, *, own_hours):
    """n members of Alpha with settings rows and time off; the first uses own hours if asked."""
    users = get_user_model().objects
    members = []
    for i in range(n):
        user = users.create_user(email=f"bulk{i}@example.com", password=None)
        m = CompanyMembership.objects.create(
            company=world["c1"], user=user, status="active", access_level="user", joined_at=timezone.now(),
        )
        settings_for(m, use_own_hours=own_hours and i == 0, timezone="Asia/Karachi" if i % 3 else "")
        time_off(m, MON, MON + timedelta(days=i % 4), effect="no_new_leads")
        time_off(m, MON, effect="no_appointments", cancelled=True)
        if own_hours and i == 0:
            nine_to_five(m, range(7))
        members.append(m)
    return members


@pytest.mark.parametrize("n", [1, 10, 100])
@pytest.mark.parametrize("own_hours,expected", [(False, 3), (True, 4)])
def test_query_count_does_not_grow_with_members(world, django_assert_num_queries, n, own_hours, expected):
    members = _many(world, n, own_hours=own_hours)
    with django_assert_num_queries(expected):
        result = availability_for(world["c1"], members, utc(2027, 1, 4, 12))
    assert len(result) == n


def test_one_query_when_nobody_asked_is_active(world, django_assert_num_queries):
    with django_assert_num_queries(1):
        assert availability_for(world["c1"], [uuid4(), world["other"]], utc(2027, 1, 4, 12)) == {}


@pytest.mark.parametrize("own_hours,expected", [(False, 3), (True, 4)])
def test_availability_at_keeps_its_query_count(world, django_assert_num_queries, own_hours, expected):
    """The shared core did not change availability_at's queries: membership, settings, time off, hours."""
    m = world["user"]
    settings_for(m, use_own_hours=own_hours)
    nine_to_five(m)
    time_off(m, MON)
    with django_assert_num_queries(expected):
        availability_at(m, utc(2027, 1, 4, 15))


def test_time_off_is_read_only_for_the_window_of_local_dates(world):
    """Past and future entries outside the window are not fetched."""
    m = world["user"]
    time_off(m, date(2026, 1, 1), date(2026, 1, 31))
    time_off(m, date(2028, 1, 1))
    current = time_off(m, MON)
    with CaptureQueriesContext(connection) as queries:
        r = availability_for(world["c1"], [m], utc(2027, 1, 4, 12))[m.pk]
    assert [s.id for s in r.applicable_time_off] == [current.pk]
    (sql,) = [q["sql"] for q in queries if "availability_membertimeoff" in q["sql"]]
    assert "ends_on" in sql and "starts_on" in sql and "cancelled_at" in sql
