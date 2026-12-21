"""
GET /api/v1/auth/me/workspaces/ (Stage 10, step 5): the workspaces the signed-in person can open,
with their own access level and job roles in each. Read from current memberships on every request.
"""

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.services import set_membership_status
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role

from .helpers import PASSWORD, bearer, tokens_for

pytestmark = pytest.mark.django_db

URL = reverse("auth-me-workspaces")
ITEM_KEYS = {"id", "name", "slug", "status", "timezone", "membership"}
MEMBERSHIP_KEYS = {"id", "access_level", "joined_at", "job_roles"}
SYSTEM = Actor.system()


def company(name, status="active", tz="UTC"):
    return Company.objects.create(name=name, slug=name.lower().replace(" ", "-"), status=status, timezone=tz)


def member(company, user, level="user", status="active"):
    return CompanyMembership.objects.create(
        company=company, user=user, access_level=level, status=status,
        joined_at=timezone.now() if status == "active" else None,
    )


@pytest.fixture
def me(catalog):
    return User.objects.create_user(email="me@example.com", password=PASSWORD)


@pytest.fixture
def mine(me):
    stranger = User.objects.create_user(email="stranger@example.com", password=PASSWORD)
    c = {
        "alpha": company("Alpha", tz="America/Chicago"), "beta": company("beta co"),
        "gamma": company("Gamma", status="suspended"), "delta": company("Delta"),
        "epsilon": company("Epsilon"), "zeta": company("Zeta", status="trial"),
        "secret": company("Secret"),
    }
    m = {
        "alpha": member(c["alpha"], me, "admin"), "beta": member(c["beta"], me, "user"),
        "gamma": member(c["gamma"], me, "read_only"), "delta": member(c["delta"], me, status="pending"),
        "epsilon": member(c["epsilon"], me, status="removed"), "zeta": member(c["zeta"], me),
    }
    member(c["secret"], stranger, "admin")
    member(c["alpha"], stranger, "user")
    return c, m


def names(response):
    return [item["name"] for item in response.json()["results"]]


def test_only_the_workspaces_i_can_open_with_my_own_access(me, mine):
    c, m = mine
    response = jwt_client(me).get(URL)
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {"count", "next", "previous", "results"} and body["count"] == 4
    assert names(response) == ["Alpha", "beta co", "Gamma", "Zeta"]  # pending and removed are not listed
    alpha = body["results"][0]
    assert set(alpha) == ITEM_KEYS and set(alpha["membership"]) == MEMBERSHIP_KEYS
    assert (alpha["id"], alpha["slug"], alpha["status"], alpha["timezone"]) == (str(c["alpha"].pk), "alpha", "active", "America/Chicago")
    assert (alpha["membership"]["id"], alpha["membership"]["access_level"]) == (str(m["alpha"].pk), "admin")
    assert alpha["membership"]["joined_at"] is not None and alpha["membership"]["job_roles"] == []
    levels = {item["name"]: (item["status"], item["membership"]["access_level"]) for item in body["results"]}
    assert levels == {
        "Alpha": ("active", "admin"), "beta co": ("active", "user"),
        "Gamma": ("suspended", "read_only"), "Zeta": ("trial", "user"),
    }


def test_a_suspended_workspace_is_listed_but_still_cannot_be_opened(me, mine):
    c, _ = mine
    client = jwt_client(me)
    assert "Gamma" in names(client.get(URL))
    opened = client.get(reverse("company-me", kwargs={"company_id": c["gamma"].pk}))
    # The existing tenant check's answer (its JSON body carries the message; the code is internal).
    assert opened.status_code == 403 and opened.data["detail"].code == "company_suspended"
    assert opened.json() == {"detail": "This company is suspended."}


def test_job_roles_are_my_active_ones_by_name(me, mine):
    c, m = mine
    roles = {n: JobRole.objects.create(company=c["alpha"], name=n, slug=n.lower()) for n in ("Sales", "Legacy", "Operations")}
    for role in roles.values():
        assign_job_role(m["alpha"], role)
    JobRole.objects.filter(pk=roles["Legacy"].pk).update(is_active=False)
    alpha = jwt_client(me).get(URL).json()["results"][0]
    assert [(r["name"], r["slug"]) for r in alpha["membership"]["job_roles"]] == [("Operations", "operations"), ("Sales", "sales")]
    assert set(alpha["membership"]["job_roles"][0]) == {"id", "name", "slug"}


def test_nobody_else_is_ever_listed_and_no_parameter_selects_another_user(me, mine):
    stranger = User.objects.get(email="stranger@example.com")
    client = jwt_client(me)
    expected = names(client.get(URL))
    for query in (f"?user={stranger.pk}", f"?user_id={stranger.pk}", "?email=stranger@example.com", "?status=pending", "?all=1"):
        assert names(client.get(URL + query)) == expected
    assert "Secret" not in expected
    assert names(jwt_client(stranger).get(URL)) == ["Alpha", "Secret"]


def test_a_removal_disappears_on_the_next_request_with_the_same_token(me, mine):
    _, m = mine
    client = bearer(tokens_for("me@example.com")["access"])  # a real session, no workspace in its token
    set_membership_status(SYSTEM, m["beta"], "removed")
    assert "beta co" not in names(client.get(URL))
    set_membership_status(SYSTEM, CompanyMembership.objects.get(pk=m["beta"].pk), "active")
    assert "beta co" in names(client.get(URL))


def test_an_access_level_change_shows_on_the_next_request(me, mine):
    from apps.access.services import change_access_level

    _, m = mine
    client = jwt_client(me)
    change_access_level(SYSTEM, m["beta"], "read_only")
    beta = next(i for i in client.get(URL).json()["results"] if i["name"] == "beta co")
    assert beta["membership"]["access_level"] == "read_only"


def test_no_memberships_is_an_empty_list(me):
    assert jwt_client(me).get(URL).json() == {"count": 0, "next": None, "previous": None, "results": []}


def test_pages_of_twenty_five(me):
    for i in range(27):
        member(company(f"Company {i:02d}"), me)
    client = jwt_client(me)
    first = client.get(URL).json()
    assert first["count"] == 27 and len(first["results"]) == 25 and first["next"]
    second = client.get(URL + "?page=2").json()
    assert [item["name"] for item in second["results"]] == ["Company 25", "Company 26"]


def test_the_query_count_does_not_grow_with_the_workspaces(me, django_assert_num_queries):
    client = jwt_client(me)
    member(company("Only"), me)
    with django_assert_num_queries(4):  # user, count, page, job roles
        assert client.get(URL).json()["count"] == 1
    for i in range(6):
        m = member(company(f"More {i}"), me)
        assign_job_role(m, JobRole.objects.create(company=m.company, name="Sales", slug="sales"))
    with django_assert_num_queries(4):
        assert client.get(URL).json()["count"] == 7


def test_signed_out_or_revoked_is_401(me, mine):
    from rest_framework.test import APIClient

    pair = tokens_for("me@example.com")
    User.objects.filter(pk=me.pk).update(credentials_version=3)
    for client in (APIClient(), bearer(pair["access"])):
        response = client.get(URL)
        assert response.status_code == 401 and response["Cache-Control"] == "no-store"


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_it_is_read_only(me, method):
    assert getattr(jwt_client(me), method)(URL, {}, format="json").status_code == 405


def test_creating_is_off_by_default(me):
    # Step 6 adds POST behind WORKSPACE_CREATION_ENABLED, which is off unless set: 404, nothing made.
    response = jwt_client(me).post(URL, {"name": "Another"}, format="json")
    assert response.status_code == 404 and response["Cache-Control"] == "no-store"
    assert not Company.objects.filter(name="Another").exists()
