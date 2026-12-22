"""
Stage 11.4 Phase 2c, API level:

    GET   /api/v1/companies/{c}/members/{m}/time-off/
    POST  /api/v1/companies/{c}/members/{m}/time-off/
    PATCH /api/v1/companies/{c}/members/{m}/time-off/{id}/
    POST  /api/v1/companies/{c}/members/{m}/time-off/{id}/cancel/

The rules are the services' (``test_time_off_services.py``); here: read rules, filters, paging,
ordering, the representation and its state, strict bodies, error mapping, headers, query counts
and the schema. "Now" is pinned to 2030-06-15 12:00 UTC.
"""

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access.models import MembershipPermission
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, User
from apps.availability import time_off as to
from apps.availability.models import AvailabilityChangeLog, MemberTimeOff

from .support import settings_for, time_off

pytestmark = pytest.mark.django_db

NOW = datetime(2030, 6, 15, 12, 0, tzinfo=UTC)
TODAY = date(2030, 6, 15)
D = timedelta(days=1)
MANAGE = "team.manage_availability"
ITEM_KEYS = {"id", "starts_on", "ends_on", "effect", "note", "cancelled_at", "state", "version", "created_at", "updated_at"}


@pytest.fixture(autouse=True)
def pinned_now(monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: NOW)


@pytest.fixture
def team(svc):
    s = svc
    s["avm"] = s["member"](s["c1"], "avm@example.com", "user")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    MembershipPermission.objects.create(membership=s["avm"], permission=s["catalog"][MANAGE], effect="grant")
    return s


def _target(s, target):
    target = s[target] if isinstance(target, str) else target
    return getattr(target, "pk", target)


def list_url(s, target, company="c1"):
    return reverse("member-time-off", kwargs={"company_id": s[company].pk, "membership_id": _target(s, target)})


def detail_url(s, target, entry_id, company="c1"):
    return reverse("member-time-off-detail",
                   kwargs={"company_id": s[company].pk, "membership_id": _target(s, target), "time_off_id": entry_id})


def cancel_url(s, target, entry_id, company="c1"):
    return reverse("member-time-off-cancel",
                   kwargs={"company_id": s[company].pk, "membership_id": _target(s, target), "time_off_id": entry_id})


def client(s, who):
    return jwt_client(s[who].user)


def outcome(r):
    return r.status_code, r.json().get("code")


def body(starts_on="2030-06-20", ends_on="2030-06-21", effect="no_new_leads", **extra):
    return {"starts_on": starts_on, "ends_on": ends_on, "effect": effect, **extra}


def version(entry):
    entry.refresh_from_db()
    return to.time_off_version(entry)


# --- GET ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reader", ["admin", "avm", "user", "ro", "manager"])
@pytest.mark.parametrize("target", ["admin", "admin2", "user", "ro"])
def test_any_active_member_reads_any_active_members_time_off(team, reader, target):
    entry = time_off(team[target], TODAY + D)
    r = client(team, reader).get(list_url(team, target))
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    assert r.json()["count"] == 1 and r.json()["results"][0]["id"] == str(entry.pk)


def test_an_item_has_the_documented_fields_and_state(team):
    entry = time_off(team["user"], TODAY - D, TODAY + D, note="trip")
    item = client(team, "ro").get(list_url(team, "user")).json()["results"][0]
    assert set(item) == ITEM_KEYS
    assert (item["starts_on"], item["ends_on"], item["effect"], item["note"], item["state"]) == (
        "2030-06-14", "2030-06-16", "no_new_leads", "trip", "ongoing")
    assert item["cancelled_at"] is None and item["version"] == to.time_off_version(entry)


def test_states_follow_the_members_zone_at_request_time(team, monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: datetime(2030, 6, 15, 23, 0, tzinfo=UTC))
    time_off(team["user"], date(2030, 6, 16))
    state = lambda: client(team, "admin").get(list_url(team, "user")).json()["results"][0]["state"]  # noqa: E731
    assert state() == "upcoming"
    settings_for(team["user"], timezone="Pacific/Kiritimati")
    assert state() == "ongoing"


@pytest.mark.parametrize("state", ["pending", "removed", "disabled", "other_company", "unknown"])
def test_inactive_and_foreign_members_are_404(team, state):
    target = {
        "pending": lambda: team["member"](team["c1"], "p@example.com", "user", status="pending"),
        "removed": lambda: team["member"](team["c1"], "r@example.com", "user", status="removed"),
        "disabled": lambda: team["user2"],
        "other_company": lambda: team["other"],
        "unknown": lambda: uuid.uuid4(),
    }[state]()
    if state == "disabled":
        User.objects.filter(pk=target.user_id).update(is_active=False)
    c = client(team, "admin")
    assert outcome(c.get(list_url(team, target))) == (404, "member_not_found")
    assert outcome(c.post(list_url(team, target), body(), format="json")) == (404, "member_not_found")
    assert not MemberTimeOff.objects.exists()


def test_a_member_of_another_company_cannot_read(team):
    assert client(team, "other").get(list_url(team, "user")).status_code == 404


def test_unauthenticated_is_401(team):
    assert APIClient().get(list_url(team, "user")).status_code == 401


def test_cancelled_entries_are_hidden_unless_asked_for(team):
    time_off(team["user"], TODAY + D)
    time_off(team["user"], TODAY + 2 * D, cancelled=True)
    c = client(team, "user")
    assert c.get(list_url(team, "user")).json()["count"] == 1
    assert c.get(list_url(team, "user") + "?include_cancelled=false").json()["count"] == 1
    items = c.get(list_url(team, "user") + "?include_cancelled=true").json()["results"]
    assert [i["state"] for i in items] == ["upcoming", "cancelled"]


def test_from_and_to_keep_overlapping_entries(team):
    early = time_off(team["user"], date(2030, 7, 1), date(2030, 7, 5))
    middle = time_off(team["user"], date(2030, 7, 10), date(2030, 7, 10))
    late = time_off(team["user"], date(2030, 7, 20), date(2030, 7, 25))
    ids = lambda q: [i["id"] for i in client(team, "user").get(list_url(team, "user") + q).json()["results"]]  # noqa: E731
    assert ids("?from=2030-07-05&to=2030-07-20") == [str(early.pk), str(middle.pk), str(late.pk)]  # edges included
    assert ids("?from=2030-07-06&to=2030-07-19") == [str(middle.pk)]
    assert ids("?from=2030-07-11") == [str(late.pk)]
    assert ids("?to=2030-07-09") == [str(early.pk)]
    assert ids("?from=2030-07-10&to=2030-07-10") == [str(middle.pk)]


@pytest.mark.parametrize("query, code", [
    ("?from=2030-7-1", "invalid_date"),
    ("?to=yesterday", "invalid_date"),
    ("?from=2030-02-30", "invalid_date"),
    ("?from=2030-07-02&to=2030-07-01", "invalid_range"),
    ("?include_cancelled=yes", "invalid_request"),
    ("?include_cancelled=1", "invalid_request"),
])
def test_invalid_list_parameters_are_400(team, query, code):
    assert outcome(client(team, "user").get(list_url(team, "user") + query)) == (400, code)


def test_25_a_page_in_a_stable_order(team):
    entries = [time_off(team["user"], TODAY + (30 - i % 3) * D) for i in range(30)]  # many share a start date
    expected = [str(e.pk) for e in sorted(entries, key=lambda e: (e.starts_on, e.created_at, str(e.pk)))]
    c = client(team, "user")
    first = c.get(list_url(team, "user")).json()
    second = c.get(first["next"]).json()
    assert first["count"] == 30 and len(first["results"]) == 25 and len(second["results"]) == 5
    got = [i["id"] for i in first["results"] + second["results"]]
    assert sorted(got) == sorted(expected)
    rows = list(MemberTimeOff.objects.filter(membership=team["user"]).order_by("starts_on", "created_at", "id"))
    assert got == [str(e.pk) for e in rows]
    assert c.get(list_url(team, "user") + "?page=3").status_code == 404


# --- POST -----------------------------------------------------------------------------------------


def test_post_creates_and_returns_201(team):
    r = client(team, "user").post(list_url(team, "user"), body(note="trip"), format="json")
    assert r.status_code == 201 and r["Cache-Control"] == "no-store"
    item = r.json()
    assert set(item) == ITEM_KEYS and item["state"] == "upcoming" and item["note"] == "trip"
    assert MemberTimeOff.objects.get().pk == uuid.UUID(item["id"])
    assert AvailabilityChangeLog.objects.get().kind == "time_off_created"


@pytest.mark.parametrize("who, target, status, code", [
    ("admin", "admin2", 201, None), ("avm", "user", 201, None), ("avm", "admin", 403, "only_admin_manages_admin"),
    ("user", "user2", 403, "not_authorized"), ("ro", "ro", 403, "read_only_cannot_modify"),
])
def test_post_follows_the_matrix(team, who, target, status, code):
    r = client(team, who).post(list_url(team, target), body(), format="json")
    assert r.status_code == status
    if code:
        assert r.json()["code"] == code and not MemberTimeOff.objects.exists()


@pytest.mark.parametrize("payload, code", [
    (body(starts_on="2030-06-14"), "backdated"),
    (body(ends_on="2030-06-19"), "dates_out_of_order"),
    (body(ends_on="2031-06-21"), "too_long"),  # 367 days
    (body(starts_on="2032-06-16", ends_on="2032-06-16"), "too_far_ahead"),
    (body(effect="vacation"), "invalid_effect"),
    (body(note="n" * 501), "note_too_long"),
    (body(starts_on="20/06/2030"), "invalid_date"),
    ({"starts_on": "2030-06-20", "effect": "no_new_leads"}, "invalid_request"),
    (body(state="upcoming"), "unknown_field"),
    (body(expected_version="0" * 64), "unknown_field"),
    ([], "invalid_request"),
])
def test_invalid_post_bodies_are_400(team, payload, code):
    assert outcome(client(team, "user").post(list_url(team, "user"), payload, format="json")) == (400, code)
    assert not MemberTimeOff.objects.exists()


def test_only_json_is_accepted(team):
    entry = time_off(team["user"], TODAY + D)
    c = client(team, "user")
    assert c.post(list_url(team, "user"), body()).status_code == 415
    assert c.patch(detail_url(team, "user", entry.pk), {"expected_version": "0" * 64}).status_code == 415
    assert c.post(cancel_url(team, "user", entry.pk), {"expected_version": "0" * 64}).status_code == 415


def test_a_suspended_company_refuses_time_off(team):
    Company.objects.filter(pk=team["c1"].pk).update(status=Company.Status.SUSPENDED)
    assert client(team, "admin").post(list_url(team, "user"), body(), format="json").status_code == 403
    assert client(team, "admin").get(list_url(team, "user")).status_code == 403


# --- PATCH and cancel -------------------------------------------------------------------------------


def test_patch_and_cancel_over_the_api(team):
    entry = time_off(team["user"], TODAY + 5 * D)
    c = client(team, "avm")
    r = c.patch(detail_url(team, "user", entry.pk), {"expected_version": version(entry), "note": "x"}, format="json")
    assert r.status_code == 200 and r.json()["note"] == "x" and r.json()["version"] == version(entry)
    r = c.post(cancel_url(team, "user", entry.pk), {"expected_version": version(entry)}, format="json")
    assert r.status_code == 200 and r.json()["state"] == "cancelled" and r.json()["cancelled_at"]
    assert [e.kind for e in AvailabilityChangeLog.objects.order_by("created_at")] == ["time_off_edited", "time_off_cancelled"]


def test_patch_with_only_the_version_is_a_no_op(team):
    entry = time_off(team["user"], TODAY + 5 * D)
    r = client(team, "user").patch(detail_url(team, "user", entry.pk), {"expected_version": version(entry)}, format="json")
    assert r.status_code == 200 and not AvailabilityChangeLog.objects.exists()


def test_conflicts_are_409(team):
    c = client(team, "user")
    past = time_off(team["user"], TODAY - 3 * D, TODAY - D)
    ongoing = time_off(team["user"], TODAY - D, TODAY + D)
    gone = time_off(team["user"], TODAY + D, cancelled=True)
    upcoming = time_off(team["user"], TODAY + D)
    assert outcome(c.patch(detail_url(team, "user", past.pk), {"expected_version": version(past), "note": "x"},
                           format="json")) == (409, "time_off_not_editable")
    assert outcome(c.patch(detail_url(team, "user", ongoing.pk), {"expected_version": version(ongoing),
                           "effect": "no_appointments"}, format="json")) == (409, "time_off_not_editable")
    assert outcome(c.post(cancel_url(team, "user", ongoing.pk), {"expected_version": version(ongoing)},
                          format="json")) == (409, "time_off_not_editable")
    assert outcome(c.post(cancel_url(team, "user", gone.pk), {"expected_version": version(gone)},
                          format="json")) == (409, "time_off_cancelled")
    assert outcome(c.patch(detail_url(team, "user", upcoming.pk), {"expected_version": "f" * 64, "note": "x"},
                           format="json")) == (409, "stale_version")
    assert not AvailabilityChangeLog.objects.exists()


def test_an_ongoing_entry_is_shortened_to_yesterday_over_the_api(team):
    entry = time_off(team["user"], TODAY - 3 * D, TODAY + 3 * D)
    r = client(team, "user").patch(detail_url(team, "user", entry.pk),
                                   {"expected_version": version(entry), "ends_on": "2030-06-14"}, format="json")
    assert r.status_code == 200 and (r.json()["ends_on"], r.json()["state"]) == ("2030-06-14", "past")


def test_another_members_entry_is_404_under_this_member(team):
    entry = time_off(team["user2"], TODAY + D)
    foreign = time_off(team["other"], TODAY + D)
    c = client(team, "admin")
    for e in (entry, foreign):
        assert outcome(c.patch(detail_url(team, "user", e.pk), {"expected_version": version(e), "note": "x"},
                               format="json")) == (404, "time_off_not_found")
        assert outcome(c.post(cancel_url(team, "user", e.pk), {"expected_version": version(e)},
                              format="json")) == (404, "time_off_not_found")


@pytest.mark.parametrize("payload, code", [
    ({"note": "x"}, "invalid_request"),
    ({"expected_version": "nope", "note": "x"}, "invalid_request"),
    ({"expected_version": "0" * 64, "cancelled_at": None}, "unknown_field"),
    ("text", "invalid_request"),
])
def test_invalid_patch_bodies_are_400(team, payload, code):
    entry = time_off(team["user"], TODAY + D)
    assert outcome(client(team, "user").patch(detail_url(team, "user", entry.pk), payload, format="json")) == (400, code)


@pytest.mark.parametrize("payload, code", [
    ({}, "invalid_request"),
    ({"expected_version": "0" * 64, "note": "x"}, "unknown_field"),
    ({"expected_version": 5}, "invalid_request"),
])
def test_invalid_cancel_bodies_are_400(team, payload, code):
    entry = time_off(team["user"], TODAY + D)
    assert outcome(client(team, "user").post(cancel_url(team, "user", entry.pk), payload, format="json")) == (400, code)


def test_read_only_reads_but_cannot_patch_or_cancel_its_own(team):
    entry = time_off(team["ro"], TODAY + D)
    c = client(team, "ro")
    assert c.get(list_url(team, "ro")).status_code == 200
    assert outcome(c.patch(detail_url(team, "ro", entry.pk), {"expected_version": version(entry), "note": "x"},
                           format="json")) == (403, "read_only_cannot_modify")
    assert outcome(c.post(cancel_url(team, "ro", entry.pk), {"expected_version": version(entry)},
                          format="json")) == (403, "read_only_cannot_modify")


# --- query counts -----------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "avm"])
def test_query_counts(team, who, django_assert_max_num_queries):
    for i in range(30):
        time_off(team["user"], TODAY + (i + 1) * D)
    c = client(team, who)
    with django_assert_max_num_queries(7):  # the same for 1 or 25 items
        assert c.get(list_url(team, "user")).status_code == 200
    # Writes: auth, tenant, the locked re-reads, a manager's overrides, the settings row (its zone
    # decides "today"), the entry, the write, its audit row, and the zone again for the response.
    with django_assert_max_num_queries(14):
        r = c.post(list_url(team, "user"), body(), format="json")
    assert r.status_code == 201
    entry = MemberTimeOff.objects.get(pk=r.json()["id"])
    current = version(entry)
    with django_assert_max_num_queries(14):
        assert c.patch(detail_url(team, "user", entry.pk), {"expected_version": current, "note": "x"},
                       format="json").status_code == 200
    current = version(entry)
    with django_assert_max_num_queries(14):
        assert c.post(cancel_url(team, "user", entry.pk), {"expected_version": current},
                      format="json").status_code == 200


# --- schema -----------------------------------------------------------------------------------------


def test_the_schema_documents_the_four_operations():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    paths = schema["paths"]
    base = "/api/v1/companies/{company_id}/members/{membership_id}/time-off/"
    assert {"get", "post"} <= set(paths[base])
    assert {"patch"} == set(paths[base + "{time_off_id}/"]) - {"parameters"}
    assert {"post"} == set(paths[base + "{time_off_id}/cancel/"]) - {"parameters"}
    names = {p["name"] for p in paths[base]["get"]["parameters"]}
    assert {"page", "include_cancelled", "from", "to"} <= names
    assert schema["components"]["schemas"]["PaginatedTimeOffList"]
    assert schema["components"]["schemas"]["EffectEnum"]["enum"] == ["grant", "deny"]  # Stage 11.2's name kept
