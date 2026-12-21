"""
GET /api/v1/companies/{company_id}/me/ (Stage 10, step 5): the caller's OWN context in one workspace.
The permission values must be exactly the resolver's (the ones the server enforces with), and the
usual tenant rules apply.
"""

import uuid

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.access import registry, resolver
from apps.access.actors import Actor
from apps.access.models import MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, set_membership_status, set_permission_override
from apps.accounts.models import Company, CompanyMembership, JobRole
from apps.accounts.services import assign_job_role

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CODES = {d.code for d in registry.all_definitions()}


def path(company):
    return reverse("company-me", kwargs={"company_id": getattr(company, "pk", company)})


def get(membership, company=None):
    return jwt_client(membership.user).get(path(company or membership.company))


def enforced(membership):
    """What the server enforces with: the resolver, on a freshly loaded membership."""
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=membership.pk)).values)


def test_the_shape_is_exactly_company_membership_permissions(svc):
    response = get(svc["user"])
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {"company", "membership", "permissions"}
    assert body["company"] == {
        "id": str(svc["c1"].pk), "name": "Alpha", "slug": "alpha", "status": "trial", "timezone": "UTC",
    }
    assert set(body["membership"]) == {"id", "access_level", "joined_at", "job_roles"}
    assert (body["membership"]["id"], body["membership"]["access_level"]) == (str(svc["user"].pk), "user")
    assert set(body["permissions"]) == CODES


@pytest.mark.parametrize("who", ["admin", "user", "ro", "manager", "admin2"])
def test_permissions_are_exactly_what_the_resolver_enforces(svc, who):
    assert get(svc[who]).json()["permissions"] == enforced(svc[who])


def test_an_admin_gets_every_permission_at_its_highest(svc):
    permissions = get(svc["admin"]).json()["permissions"]
    for definition in registry.all_definitions():
        assert permissions[definition.code] == definition.highest


def test_overrides_show_exactly_as_enforced(svc):
    user = svc["user"]
    set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant"))
    set_permission_override(SYSTEM, user, OverrideSpec("leads.edit", "deny"))
    set_permission_override(SYSTEM, user, OverrideSpec("leads.scope", "grant", "all"))
    permissions = get(user).json()["permissions"]
    assert (permissions["leads.delete"], permissions["leads.edit"], permissions["leads.scope"]) == (True, False, "all")
    assert permissions == enforced(user)


def test_the_read_only_clamp_applies_whatever_is_stored(svc):
    ro = svc["ro"]
    # Stored directly: a grant the clamp must override (the services would not store it).
    MembershipPermission.objects.create(membership=ro, permission=svc["catalog"]["leads.create"], effect="grant")
    permissions = get(ro).json()["permissions"]
    assert permissions["leads.create"] is False and permissions == enforced(ro)


def test_a_retired_permission_is_ignored_as_the_resolver_ignores_it(svc):
    user = svc["user"]
    set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant"))
    assert get(user).json()["permissions"]["leads.delete"] is True
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    permissions = get(user).json()["permissions"]
    assert permissions["leads.delete"] is False and permissions == enforced(user)


def test_the_values_come_from_the_resolver_itself_once_per_request(svc, monkeypatch):
    calls = []
    real = resolver.get_effective

    def spy(membership):
        calls.append(membership.pk)
        return real(membership)

    monkeypatch.setattr(resolver, "get_effective", spy)
    body = get(svc["manager"]).json()
    assert calls == [svc["manager"].pk]
    assert body["permissions"] == dict(real(CompanyMembership.objects.get(pk=svc["manager"].pk)).values)


def test_job_roles_are_my_active_ones_by_name(svc):
    user = svc["user"]
    roles = {n: JobRole.objects.create(company=svc["c1"], name=n, slug=n.lower()) for n in ("Sales", "Legacy", "Operations")}
    for role in roles.values():
        assign_job_role(user, role)
    JobRole.objects.filter(pk=roles["Legacy"].pk).update(is_active=False)
    other_role = JobRole.objects.create(company=svc["c2"], name="Secret", slug="secret")
    assign_job_role(svc["other"], other_role)
    job_roles = get(user).json()["membership"]["job_roles"]
    assert [(r["name"], r["slug"]) for r in job_roles] == [("Operations", "operations"), ("Sales", "sales")]


def test_it_shows_my_own_context_only(svc):
    content = get(svc["user"]).content.decode()
    for other in ("admin", "ro", "manager", "admin2", "other"):
        assert str(svc[other].pk) not in content and svc[other].user.email not in content


def test_a_change_shows_on_the_next_request(svc):
    user = svc["user"]
    change_access_level(SYSTEM, user, "read_only")
    body = get(user).json()
    assert body["membership"]["access_level"] == "read_only" and body["permissions"] == enforced(user)
    assert body["permissions"]["leads.create"] is False


def test_tenant_rules(svc):
    c1 = svc["c1"]
    pending = svc["member"](c1, "pending@example.com", "user", status="pending")
    removed = svc["member"](c1, "removed@example.com", "user")
    set_membership_status(SYSTEM, removed, "removed")
    for membership, company in (
        (svc["other"], c1),  # a member of another company
        (pending, c1), (removed, c1),
        (svc["admin"], svc["c2"]),  # an Admin, of another company
        (svc["admin"], uuid.uuid4()),  # no such company
    ):
        response = get(membership, company)
        assert response.status_code == 404 and response["Cache-Control"] == "no-store"
    anonymous = APIClient().get(path(c1))
    assert anonymous.status_code == 401 and anonymous["Cache-Control"] == "no-store"
    Company.objects.filter(pk=c1.pk).update(status="suspended")
    suspended = get(svc["admin"])
    assert suspended.status_code == 403 and suspended.data["detail"].code == "company_suspended"
    assert suspended["Cache-Control"] == "no-store"


def test_an_inactive_account_gets_nothing(svc):
    from apps.accounts.models import User

    User.objects.filter(pk=svc["user"].user.pk).update(is_active=False)
    assert get(svc["user"]).status_code == 401


@pytest.mark.parametrize("who,queries", [("admin", 3), ("user", 4), ("ro", 4)])
def test_query_counts(svc, who, queries, django_assert_num_queries):
    client = jwt_client(svc[who].user)
    with django_assert_num_queries(queries):  # user, tenant, job roles (+ overrides unless Admin)
        assert client.get(path(svc["c1"])).status_code == 200


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_it_is_read_only(svc, method):
    response = getattr(jwt_client(svc["admin"].user), method)(path(svc["c1"]), {}, format="json")
    assert response.status_code == 405 and response["Cache-Control"] == "no-store"
