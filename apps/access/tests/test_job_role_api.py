"""
Stage 11.1 API: the company's job roles, and giving / taking one job role of another member.

    GET    /api/v1/companies/{c}/job-roles/[?include_inactive=true]
    POST   /api/v1/companies/{c}/members/{m}/job-roles/          {"job_role_id": ...}
    DELETE /api/v1/companies/{c}/members/{m}/job-roles/{role}/

The rules themselves are covered in apps/accounts/tests/test_member_job_roles.py; here: shapes,
status codes, isolation, the query parameter, headers and the schema.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access import resolver
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog
from apps.access.services import OverrideSpec, set_permission_override
from apps.accounts.models import Company, CompanyMembership, JobRole, MembershipJobRole, MembershipJobRoleChangeLog
from apps.accounts.services import assign_job_role

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
ROLE_KEYS = {"id", "name", "slug", "is_active"}


@pytest.fixture
def api(svc):
    c1, c2 = svc["c1"], svc["c2"]
    svc["sales"] = JobRole.objects.create(company=c1, name="Sales", slug="sales")
    svc["ops"] = JobRole.objects.create(company=c1, name="Operations", slug="operations")
    svc["old"] = JobRole.objects.create(company=c1, name="Old", slug="old", is_active=False)
    svc["foreign"] = JobRole.objects.create(company=c2, name="Secret", slug="secret")
    return svc


def roles_url(company):
    return reverse("job-role-list", kwargs={"company_id": company.pk})


def member_url(company, membership):
    return reverse("member-job-roles", kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)})


def one_url(company, membership, role):
    return reverse("member-job-role", kwargs={
        "company_id": company.pk, "membership_id": getattr(membership, "pk", membership),
        "job_role_id": getattr(role, "pk", role)})


def as_(s, who):
    return jwt_client(s[who].user)


def post(client, s, target, role, **extra):
    return client.post(member_url(s["c1"], s[target] if isinstance(target, str) else target),
                       {"job_role_id": str(getattr(role, "pk", role)), **extra}, format="json")


def outcome(response):
    return response.status_code, response.json().get("code")


def held(member):
    return set(MembershipJobRole.objects.filter(membership=member).values_list("job_role__slug", flat=True))


# --- the list ------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "user", "ro", "manager"])
def test_every_member_lists_the_active_roles_of_their_company(api, who):
    r = as_(api, who).get(roles_url(api["c1"]))
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    body = r.json()
    assert set(body) == {"count", "next", "previous", "results"}
    assert [x["slug"] for x in body["results"]] == ["operations", "sales"]  # by name, active only
    assert all(set(x) == ROLE_KEYS and x["is_active"] for x in body["results"])


@pytest.mark.parametrize("who", ["admin", "manager"])
def test_managers_can_include_deactivated_roles(api, who):
    r = as_(api, who).get(roles_url(api["c1"]), {"include_inactive": "true"})
    assert r.status_code == 200
    assert [(x["slug"], x["is_active"]) for x in r.json()["results"]] == [
        ("old", False), ("operations", True), ("sales", True)
    ]


@pytest.mark.parametrize("who", ["user", "ro"])
def test_others_may_not_include_deactivated_roles(api, who):
    r = as_(api, who).get(roles_url(api["c1"]), {"include_inactive": "true"})
    assert outcome(r) == (403, "not_authorized")
    assert as_(api, who).get(roles_url(api["c1"]), {"include_inactive": "false"}).status_code == 200


def test_a_bad_include_inactive_value(api):
    assert outcome(as_(api, "admin").get(roles_url(api["c1"]), {"include_inactive": "yes"})) == (400, "invalid_request")


def test_the_list_never_shows_another_companys_roles(api):
    slugs = {x["slug"] for x in as_(api, "admin").get(roles_url(api["c1"]), {"include_inactive": "true"}).json()["results"]}
    assert "secret" not in slugs
    assert as_(api, "other").get(roles_url(api["c1"])).status_code == 404  # not a member of c1


def test_the_list_query_count_does_not_grow(api, django_assert_max_num_queries):
    client = as_(api, "admin")
    client.get(roles_url(api["c1"]))  # warm-up
    with django_assert_max_num_queries(12) as small:
        client.get(roles_url(api["c1"]))
    for i in range(20):
        JobRole.objects.create(company=api["c1"], name=f"R{i}", slug=f"r{i}")
    with django_assert_max_num_queries(len(small.captured_queries)):
        assert len(client.get(roles_url(api["c1"])).json()["results"]) == 22


# --- assigning -----------------------------------------------------------------------------------


def test_assigning_returns_201_and_the_members_active_roles(api):
    r = post(as_(api, "admin"), api, "user", api["sales"])
    assert r.status_code == 201 and r["Cache-Control"] == "no-store"
    assert r.json() == {"id": str(api["user"].pk), "job_roles": [
        {"id": str(api["sales"].pk), "name": "Sales", "slug": "sales"}]}
    assert MembershipJobRoleChangeLog.objects.count() == 1


def test_assigning_again_returns_200_and_changes_nothing(api):
    post(as_(api, "manager"), api, "user", api["sales"])
    r = post(as_(api, "manager"), api, "user", api["sales"])
    assert r.status_code == 200 and [x["slug"] for x in r.json()["job_roles"]] == ["sales"]
    assert MembershipJobRoleChangeLog.objects.count() == 1


def test_the_response_lists_active_roles_only(api):
    assign_job_role(api["user"], api["ops"])
    JobRole.objects.filter(pk=api["ops"].pk).update(is_active=False)
    r = post(as_(api, "admin"), api, "user", api["sales"])
    assert [x["slug"] for x in r.json()["job_roles"]] == ["sales"]


@pytest.mark.parametrize("who, target, expected", [
    ("manager", "admin", (403, "only_admin_manages_admin")),
    ("user", "ro", (403, "not_authorized")),
    ("ro", "user", (403, "not_authorized")),
    ("admin", "admin", (403, "cannot_edit_self")),
    ("manager", "manager", (403, "cannot_edit_self")),
])
def test_refusals_over_the_api(api, who, target, expected):
    assert outcome(post(as_(api, who), api, target, api["sales"])) == expected
    assign_job_role(api[target], api["ops"])
    assert outcome(as_(api, who).delete(one_url(api["c1"], api[target], api["ops"]))) == expected
    assert MembershipJobRoleChangeLog.objects.count() == 0


@pytest.mark.parametrize("target", ["other", "unknown"])
def test_a_member_of_another_company_or_unknown_is_404(api, target):
    membership = api["other"].pk if target == "other" else uuid.uuid4()
    assert outcome(post(as_(api, "admin"), api, membership, api["sales"])) == (404, "member_not_found")
    assert outcome(as_(api, "admin").delete(one_url(api["c1"], membership, api["sales"]))) == (404, "member_not_found")


def test_a_role_of_another_company_is_404(api):
    assert outcome(post(as_(api, "admin"), api, "user", api["foreign"])) == (404, "job_role_not_found")
    assert outcome(as_(api, "admin").delete(one_url(api["c1"], api["user"], api["foreign"]))) == (404, "job_role_not_found")


def test_a_company_id_swapped_in_the_url_finds_nothing(api):
    """c2's admin cannot reach c1's member through c2's URL, nor c1 through its own."""
    c2_admin = api["member"](api["c2"], "c2admin@example.com", "admin")
    client = jwt_client(c2_admin.user)
    r = client.post(member_url(api["c2"], api["user"]), {"job_role_id": str(api["sales"].pk)}, format="json")
    assert outcome(r) == (404, "member_not_found")
    r = client.post(member_url(api["c2"], api["other"]), {"job_role_id": str(api["sales"].pk)}, format="json")
    assert outcome(r) == (404, "job_role_not_found")
    assert client.post(member_url(api["c1"], api["user"]), {"job_role_id": str(api["sales"].pk)}, format="json").status_code == 404
    assert MembershipJobRole.objects.count() == 0


def test_a_deactivated_role_cannot_be_given(api):
    assert outcome(post(as_(api, "admin"), api, "user", api["old"])) == (400, "job_role_inactive")


@pytest.mark.parametrize("body, code", [
    ({}, "invalid_request"),
    ({"job_role_id": "not-a-uuid"}, "invalid_request"),
    ({"job_role_id": None}, "invalid_request"),
    ({"job_role_ids": []}, "unknown_field"),
])
def test_bad_bodies(api, body, code):
    r = as_(api, "admin").post(member_url(api["c1"], api["user"]), body, format="json")
    assert outcome(r) == (400, code)


def test_extra_fields_are_refused(api):
    r = post(as_(api, "admin"), api, "user", api["sales"], membership_id=str(api["admin"].pk))
    assert outcome(r) == (400, "unknown_field") and MembershipJobRole.objects.count() == 0


def test_a_list_body_is_refused(api):
    r = as_(api, "admin").post(member_url(api["c1"], api["user"]), [str(api["sales"].pk)], format="json")
    assert outcome(r) == (400, "invalid_request")


# --- removing ------------------------------------------------------------------------------------


def test_removing_returns_204(api):
    assign_job_role(api["user"], api["sales"])
    r = as_(api, "manager").delete(one_url(api["c1"], api["user"], api["sales"]))
    assert r.status_code == 204 and r["Cache-Control"] == "no-store"
    assert held(api["user"]) == set()


def test_removing_a_deactivated_role_works(api):
    assign_job_role(api["user"], api["ops"])
    JobRole.objects.filter(pk=api["ops"].pk).update(is_active=False)
    assert as_(api, "admin").delete(one_url(api["c1"], api["user"], api["ops"])).status_code == 204


def test_removing_a_role_not_held_is_404(api):
    assert outcome(as_(api, "admin").delete(one_url(api["c1"], api["user"], api["sales"]))) == (404, "job_role_not_assigned")


# --- the rest ------------------------------------------------------------------------------------


def test_job_roles_never_change_permissions(api):
    before = dict(resolver.get_effective(CompanyMembership.objects.get(pk=api["user"].pk)).values)
    log = AccessChangeLog.objects.count()
    post(as_(api, "admin"), api, "user", api["sales"])
    post(as_(api, "admin"), api, "user", api["ops"])
    assert dict(resolver.get_effective(CompanyMembership.objects.get(pk=api["user"].pk)).values) == before
    assert AccessChangeLog.objects.count() == log


def test_the_members_list_shows_the_change(api):
    post(as_(api, "admin"), api, "user", api["sales"])
    r = as_(api, "ro").get(reverse("member-detail", kwargs={"company_id": api["c1"].pk, "membership_id": api["user"].pk}))
    assert [x["slug"] for x in r.json()["job_roles"]] == ["sales"]


def test_anonymous_outsiders_and_former_members(api):
    calls = [
        ("get", roles_url(api["c1"]), None),
        ("post", member_url(api["c1"], api["user"]), {"job_role_id": str(api["sales"].pk)}),
        ("delete", one_url(api["c1"], api["user"], api["sales"]), None),
    ]
    for method, path, body in calls:
        assert getattr(APIClient(), method)(path, body, format="json").status_code == 401
        assert getattr(as_(api, "other"), method)(path, body, format="json").status_code == 404
    removed = api["member"](api["c1"], "gone@example.com", "admin", status="removed")
    for method, path, body in calls:
        assert getattr(jwt_client(removed.user), method)(path, body, format="json").status_code == 404


def test_a_suspended_company(api):
    Company.objects.filter(pk=api["c1"].pk).update(status="suspended")
    assert as_(api, "admin").get(roles_url(api["c1"])).status_code == 403
    assert post(as_(api, "admin"), api, "user", api["sales"]).status_code == 403
    assert MembershipJobRole.objects.count() == 0


@pytest.mark.parametrize("method, name", [
    ("put", "member-job-roles"), ("patch", "member-job-roles"), ("get", "member-job-roles"),
    ("post", "job-role-list"), ("put", "member-job-role"), ("get", "member-job-role"),
])
def test_unsupported_methods(api, method, name):
    path = {"member-job-roles": member_url(api["c1"], api["user"]), "job-role-list": roles_url(api["c1"]),
            "member-job-role": one_url(api["c1"], api["user"], api["sales"])}[name]
    assert getattr(as_(api, "admin"), method)(path, {}, format="json").status_code == 405


def test_the_schema_documents_the_three_endpoints():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    paths = schema["paths"]
    roles = paths["/api/v1/companies/{company_id}/job-roles/"]["get"]
    assert {p["name"] for p in roles["parameters"]} >= {"include_inactive", "page"}
    assign = paths["/api/v1/companies/{company_id}/members/{membership_id}/job-roles/"]["post"]
    assert set(assign["responses"]) == {"200", "201", "400", "403", "404"}
    assert "JobRoleAssign" in str(assign["requestBody"])
    remove = paths["/api/v1/companies/{company_id}/members/{membership_id}/job-roles/{job_role_id}/"]["delete"]
    assert set(remove["responses"]) == {"204", "403", "404"}
