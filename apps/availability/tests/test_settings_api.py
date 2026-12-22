"""
Stage 11.4 Phase 2b, API level:

    GET   /api/v1/companies/{c}/members/{m}/availability/
    PATCH /api/v1/companies/{c}/members/{m}/availability/
    PUT   /api/v1/companies/{c}/members/{m}/availability/unavailable/

The rules are the services' (``test_settings_services.py``); here: that the API reaches them, the
read rules, the response, strict bodies, error mapping, headers, tenant isolation, query counts and
the schema.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access.models import MembershipPermission
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, CompanyMembership, User
from apps.availability.models import AvailabilityChangeLog, MemberAvailability

pytestmark = pytest.mark.django_db

MANAGE = "team.manage_availability"
BODY_KEYS = {
    "membership_id", "use_own_hours", "timezone", "effective_timezone", "timezone_source",
    "unavailable", "unavailable_since", "working_hours", "version",
}


@pytest.fixture
def team(svc):
    s = svc
    s["avm"] = s["member"](s["c1"], "avm@example.com", "user")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    MembershipPermission.objects.create(membership=s["avm"], permission=s["catalog"][MANAGE], effect="grant")
    return s


def url(s, target, company="c1"):
    target = s[target] if isinstance(target, str) else target
    return reverse("member-availability", kwargs={"company_id": s[company].pk, "membership_id": getattr(target, "pk", target)})


def unavailable_url(s, target, company="c1"):
    target = s[target] if isinstance(target, str) else target
    return reverse("member-availability-unavailable",
                   kwargs={"company_id": s[company].pk, "membership_id": getattr(target, "pk", target)})


def client(s, who):
    return jwt_client(s[who].user)


def read(s, who, target):
    return client(s, who).get(url(s, target))


def patch(s, who, target, **body):
    if "expected_version" not in body:
        body["expected_version"] = read(s, "admin", target).json()["version"]
    return client(s, who).patch(url(s, target), body, format="json")


def put(s, who, target, value=True):
    return client(s, who).put(unavailable_url(s, target), {"unavailable": value}, format="json")


def outcome(r):
    return r.status_code, r.json().get("code")


def week(enabled_days=range(5), start="09:00", end="17:00"):
    return [
        {"weekday": d, "enabled": d in enabled_days,
         "start_time": start if d in enabled_days else None, "end_time": end if d in enabled_days else None}
        for d in range(7)
    ]


# --- GET ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("reader", ["admin", "avm", "user", "ro", "manager"])
@pytest.mark.parametrize("target", ["admin", "admin2", "user", "user2", "ro", "avm"])
def test_any_active_member_reads_any_active_members_availability(team, reader, target):
    r = read(team, reader, target)
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    assert set(r.json()) == BODY_KEYS and r.json()["membership_id"] == str(team[target].pk)


def test_the_defaults_for_a_member_with_nothing_stored(team):
    body = read(team, "user", "user").json()
    assert body["use_own_hours"] is False and body["timezone"] == ""
    assert (body["effective_timezone"], body["timezone_source"]) == ("UTC", "company")
    assert body["unavailable"] is False and body["unavailable_since"] is None
    assert body["working_hours"] == [
        {"weekday": d, "enabled": False, "start_time": None, "end_time": None} for d in range(7)
    ]
    assert len(body["version"]) == 64
    assert not MemberAvailability.objects.exists()  # reading creates nothing


@pytest.mark.parametrize("state", ["pending", "removed", "disabled", "other_company", "unknown"])
def test_reading_an_inactive_or_foreign_member_is_404(team, state):
    target = {
        "pending": lambda: team["member"](team["c1"], "p@example.com", "user", status="pending"),
        "removed": lambda: team["member"](team["c1"], "r@example.com", "user", status="removed"),
        "disabled": lambda: team["user2"],
        "other_company": lambda: team["other"],
        "unknown": lambda: uuid.uuid4(),
    }[state]()
    if state == "disabled":
        User.objects.filter(pk=target.user_id).update(is_active=False)
    for r in (read(team, "admin", target), patch(team, "admin", target, expected_version="0" * 64),
              put(team, "admin", target)):
        assert outcome(r) == (404, "member_not_found")


def test_a_non_member_and_a_member_of_another_company_get_404(team):
    assert client(team, "other").get(url(team, "user")).status_code == 404
    assert client(team, "other").put(unavailable_url(team, "user"), {"unavailable": True}, format="json").status_code == 404
    assert not MemberAvailability.objects.exists()


def test_unauthenticated_is_401(team):
    assert APIClient().get(url(team, "user")).status_code == 401
    assert APIClient().put(unavailable_url(team, "user"), {"unavailable": True}, format="json").status_code == 401


def test_a_suspended_company_refuses_reads_and_writes(team):
    Company.objects.filter(pk=team["c1"].pk).update(status=Company.Status.SUSPENDED)
    for r in (read(team, "admin", "user"), put(team, "admin", "user"),
              patch(team, "admin", "user", expected_version="0" * 64, use_own_hours=True)):
        assert r.status_code == 403
    assert not MemberAvailability.objects.exists()


# --- writes: the matrix over the API --------------------------------------------------------------

MATRIX = [
    ("admin", "admin", None), ("admin", "admin2", None), ("admin", "user", None), ("admin", "ro", None),
    ("avm", "avm", None), ("avm", "user", None), ("avm", "ro", None), ("avm", "admin", "only_admin_manages_admin"),
    ("user", "user", None), ("user", "user2", "not_authorized"), ("user", "admin", "not_authorized"),
    ("manager", "user", "not_authorized"),
    ("ro", "ro", "read_only_cannot_modify"), ("ro", "user", "read_only_cannot_modify"),
]


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_put_unavailable_follows_the_matrix(team, actor, target, code):
    r = put(team, actor, target)
    if code is None:
        assert r.status_code == 200 and r.json()["unavailable"] is True and r.json()["unavailable_since"]
    else:
        assert outcome(r) == (403, code)
        assert not AvailabilityChangeLog.objects.exists()


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_patch_follows_the_matrix(team, actor, target, code):
    r = patch(team, actor, target, use_own_hours=True, working_hours=week())
    if code is None:
        assert r.status_code == 200 and r.json()["use_own_hours"] is True
        assert r.json()["working_hours"][0] == {"weekday": 0, "enabled": True, "start_time": "09:00", "end_time": "17:00"}
    else:
        assert outcome(r) == (403, code)
        assert not AvailabilityChangeLog.objects.exists()


# --- PATCH ----------------------------------------------------------------------------------------


def test_patch_returns_the_new_settings_and_version(team):
    before = read(team, "user", "user").json()
    r = patch(team, "user", "user", expected_version=before["version"], timezone="Asia/Karachi")
    body = r.json()
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    assert (body["timezone"], body["effective_timezone"], body["timezone_source"]) == ("Asia/Karachi", "Asia/Karachi", "member")
    assert body["version"] != before["version"]
    assert read(team, "admin", "user").json() == body


def test_patch_with_only_the_version_is_a_no_op(team):
    r = patch(team, "user", "user")
    assert r.status_code == 200 and not MemberAvailability.objects.exists() and not AvailabilityChangeLog.objects.exists()


def test_a_stale_version_is_409_and_changes_nothing(team):
    old = read(team, "user", "user").json()["version"]
    patch(team, "user", "user", use_own_hours=True)
    r = patch(team, "user", "user", expected_version=old, timezone="Asia/Karachi")
    assert outcome(r) == (409, "stale_version")
    assert read(team, "user", "user").json()["timezone"] == ""
    assert AvailabilityChangeLog.objects.count() == 1


def test_go_unavailable_does_not_make_a_settings_edit_stale(team):
    version = read(team, "user", "user").json()["version"]
    put(team, "user", "user")
    assert patch(team, "user", "user", expected_version=version, use_own_hours=True).status_code == 200


@pytest.mark.parametrize("body, code", [
    ({"use_own_hours": True}, "invalid_request"),  # no expected_version
    ({"expected_version": "nope"}, "invalid_request"),
    ({"expected_version": "0" * 64, "status": "x"}, "unknown_field"),
    ({"expected_version": "0" * 64, "unavailable": True}, "unknown_field"),
    ({"expected_version": "0" * 64, "use_own_hours": "true"}, "invalid_request"),
    ({"expected_version": "0" * 64, "timezone": "Mars/Base"}, "invalid_timezone"),
    ({"expected_version": "0" * 64, "working_hours": week()[:6]}, "working_hours_incomplete"),
    ({"expected_version": "0" * 64, "working_hours": week() + week()[:1]}, "duplicate_weekday"),
    ({"expected_version": "0" * 64, "working_hours": week(start="09:00:00")}, "seconds_not_allowed"),
    ({"expected_version": "0" * 64, "working_hours": week(start="18:00")}, "start_not_before_end"),
])
def test_invalid_patch_bodies_are_400(team, body, code):
    assert outcome(client(team, "user").patch(url(team, "user"), body, format="json")) == (400, code)
    assert not AvailabilityChangeLog.objects.exists()


@pytest.mark.parametrize("body", [[], "text", 5, None])
def test_a_patch_body_that_is_not_an_object_is_400(team, body):
    r = client(team, "user").patch(url(team, "user"), body, format="json")
    assert outcome(r) == (400, "invalid_request")


def test_only_json_is_accepted(team):
    c = client(team, "user")
    assert c.patch(url(team, "user"), {"expected_version": "0" * 64}).status_code == 415  # multipart
    assert c.put(unavailable_url(team, "user"), "unavailable=true",
                 content_type="application/x-www-form-urlencoded").status_code == 415


def test_a_disabled_day_keeps_its_times_and_null_clears_them_over_the_api(team):
    days = week(enabled_days=[0])
    patch(team, "user", "user", working_hours=days)
    days[0]["enabled"] = False
    assert patch(team, "user", "user", working_hours=days).json()["working_hours"][0] == {
        "weekday": 0, "enabled": False, "start_time": "09:00", "end_time": "17:00"}
    assert patch(team, "user", "user", working_hours=week(enabled_days=[])).json()["working_hours"][0] == {
        "weekday": 0, "enabled": False, "start_time": None, "end_time": None}


# --- PUT unavailable -------------------------------------------------------------------------------


def test_put_is_idempotent_and_logs_real_changes_only(team):
    first = put(team, "user", "user").json()
    second = put(team, "user", "user").json()
    assert first == second and first["unavailable"] is True
    assert put(team, "user", "user", False).json()["unavailable"] is False
    assert put(team, "user", "user", False).status_code == 200
    assert [e.kind for e in AvailabilityChangeLog.objects.order_by("created_at")] == ["went_unavailable", "back_available"]


@pytest.mark.parametrize("body, code", [
    ({}, "invalid_request"),
    ({"unavailable": "true"}, "invalid_request"),
    ({"unavailable": None}, "invalid_request"),
    ({"unavailable": True, "expected_version": "0" * 64}, "unknown_field"),
    ([], "invalid_request"),
])
def test_invalid_put_bodies_are_400(team, body, code):
    r = client(team, "user").put(unavailable_url(team, "user"), body, format="json")
    assert outcome(r) == (400, code)
    assert not MemberAvailability.objects.exists()


# --- errors carry the usual headers -----------------------------------------------------------------


def test_error_responses_are_not_cached(team):
    for r in (put(team, "ro", "ro"), put(team, "admin", uuid.uuid4()),
              patch(team, "user", "user", expected_version="f" * 64, use_own_hours=True)):
        assert r["Cache-Control"] == "no-store" and set(r.json()) == {"detail", "code"}


def test_a_member_removed_after_loading_the_page_gets_404(team):
    version = read(team, "admin", "user").json()["version"]
    CompanyMembership.objects.filter(pk=team["user"].pk).update(status="removed")
    assert outcome(patch(team, "admin", "user", expected_version=version, use_own_hours=True)) == (404, "member_not_found")


# --- query counts -----------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "avm"])
def test_query_counts(team, who, django_assert_max_num_queries):
    c = client(team, who)
    with django_assert_max_num_queries(6):
        version = c.get(url(team, "user")).json()["version"]
    # 16 fixed (auth, tenant, the locked re-reads, the actor's overrides for a manager, the settings
    # row, two log rows, the response) plus one per changed day: five here, seven at most.
    with django_assert_max_num_queries(21):
        r = c.patch(url(team, "user"), {"expected_version": version, "use_own_hours": True,
                                        "timezone": "Asia/Karachi", "working_hours": week()}, format="json")
    assert r.status_code == 200
    with django_assert_max_num_queries(15):
        assert c.put(unavailable_url(team, "user"), {"unavailable": True}, format="json").status_code == 200


# --- schema -----------------------------------------------------------------------------------------


def test_the_schema_documents_the_three_operations():
    paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
    base = "/api/v1/companies/{company_id}/members/{membership_id}/availability/"
    assert {"get", "patch"} <= set(paths[base]) and "put" not in paths[base] and "post" not in paths[base]
    assert set(paths[base + "unavailable/"]) - {"parameters"} == {"put"}
    assert {"200", "400", "403", "404", "409"} <= set(paths[base]["patch"]["responses"])
