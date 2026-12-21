"""
GET /api/v1/companies/{company_id}/members/ and .../members/{membership_id}/ (Stage 10, step 7).

Every active member sees the basic fields of every active teammate; a caller whose effective
permissions include team.manage_access also sees email, access level, dates and each member's
effective permissions (the resolver's values, never stored overrides). Company-scoped like every
company endpoint; read only.
"""

import uuid

import pytest
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access import registry, resolver
from apps.access.actors import Actor
from apps.access.models import MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, set_membership_status, set_permission_override
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role
from apps.authn import sessions

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CODES = {d.code for d in registry.all_definitions()}
BASIC = {"id", "first_name", "last_name", "full_name", "job_roles"}
ACCESS = BASIC | {"email", "access_level", "joined_at", "last_login", "permissions"}
SENSITIVE = ACCESS - BASIC


def list_url(company):
    return reverse("member-list", kwargs={"company_id": getattr(company, "pk", company)})


def detail_url(company, membership):
    return reverse("member-detail", kwargs={
        "company_id": getattr(company, "pk", company), "membership_id": getattr(membership, "pk", membership)})


def listed(caller, company=None):
    response = jwt_client(caller.user).get(list_url(company or caller.company))
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "no-store"
    return response.json()


def rows(caller, company=None):
    return listed(caller, company)["results"]


def enforced(membership):
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=membership.pk)).values)


def named(svc):
    """Give every company-one member a name, so ordering is visible."""
    names = {"admin": ("Ada", "Zed"), "user": ("Bob", "Young"), "ro": ("Cy", "Xu"),
             "admin2": ("Ada", "Able"), "manager": ("Dee", "West")}
    for key, (first, last) in names.items():
        User.objects.filter(pk=svc[key].user_id).update(first_name=first, last_name=last)
    return names


# --- what each caller sees -------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["user", "ro"])
def test_ordinary_members_get_only_the_basic_fields(svc, who):
    body = listed(svc[who])
    assert body["count"] == 5
    for row in body["results"]:
        assert set(row) == BASIC
    own = [r for r in body["results"] if r["id"] == str(svc[who].pk)]
    assert own and set(own[0]) == BASIC  # D4: the caller's own row follows the same rule


@pytest.mark.parametrize("who", ["user", "ro"])
def test_no_sensitive_value_appears_anywhere_for_ordinary_members(svc, who):
    raw = jwt_client(svc[who].user).get(list_url(svc["c1"])).content.decode()
    for word in ("@example.com", "access_level", "permissions", "last_login", "joined_at", "leads.scope", "admin"):
        assert word not in raw, word


@pytest.mark.parametrize("who", ["admin", "admin2", "manager"])
def test_access_managers_get_the_access_fields(svc, who):
    for row in rows(svc[who]):
        assert set(row) == ACCESS
        assert set(row["permissions"]) == CODES


def test_a_user_with_a_manage_access_grant_gets_the_access_view_and_without_it_does_not(svc):
    user = svc["user"]
    assert set(rows(user)[0]) == BASIC
    set_permission_override(SYSTEM, user, OverrideSpec("team.manage_access", "grant"))
    assert set(rows(user)[0]) == ACCESS


def test_read_only_with_a_stored_manage_access_grant_still_gets_the_basic_view(svc):
    ro = svc["ro"]
    MembershipPermission.objects.create(
        company=ro.company, membership=ro, permission=Permission.objects.get(code="team.manage_access"), effect="grant",
    )
    assert enforced(ro)["team.manage_access"] is False  # the Read Only clamp
    assert set(rows(ro)[0]) == BASIC


def test_a_job_role_never_grants_the_access_view(svc):
    role = JobRole.objects.create(company=svc["c1"], name="Manager", slug="manager")
    assign_job_role(svc["user"], role)
    assert set(rows(svc["user"])[0]) == BASIC


def test_the_access_values_are_the_members_own(svc):
    user = svc["user"]
    named(svc)
    User.objects.filter(pk=user.user_id).update(last_login=timezone.now())
    row = next(r for r in rows(svc["admin"]) if r["id"] == str(user.pk))
    fresh = CompanyMembership.objects.select_related("user").get(pk=user.pk)
    assert row["email"] == "user@example.com" and row["access_level"] == "user"
    assert row["joined_at"] is not None and row["last_login"] is not None
    assert (row["first_name"], row["last_name"], row["full_name"]) == ("Bob", "Young", "Bob Young")
    assert row["joined_at"].startswith(fresh.joined_at.date().isoformat())


# --- effective permissions of each member ------------------------------------------------------------------------


def test_each_members_permissions_are_exactly_what_the_resolver_enforces(svc):
    user, ro = svc["user"], svc["ro"]
    set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant"))
    set_permission_override(SYSTEM, user, OverrideSpec("leads.edit", "deny"))
    set_permission_override(SYSTEM, user, OverrideSpec("leads.scope", "grant", "all"))
    MembershipPermission.objects.create(company=ro.company, membership=ro,
                                        permission=Permission.objects.get(code="leads.delete"), effect="grant")
    for row in rows(svc["admin"]):
        member = CompanyMembership.objects.get(pk=row["id"])
        assert row["permissions"] == enforced(member), member.user.email
    by_id = {r["id"]: r["permissions"] for r in rows(svc["admin"])}
    assert by_id[str(user.pk)]["leads.delete"] is True and by_id[str(user.pk)]["leads.edit"] is False
    assert by_id[str(user.pk)]["leads.scope"] == "all"
    assert by_id[str(ro.pk)]["leads.delete"] is False  # clamped
    for definition in registry.all_definitions():
        assert by_id[str(svc["admin2"].pk)][definition.code] == definition.highest


def test_a_retired_permission_is_ignored_as_the_resolver_ignores_it(svc):
    user = svc["user"]
    set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant"))
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    row = next(r for r in rows(svc["admin"]) if r["id"] == str(user.pk))
    assert row["permissions"] == enforced(user) and row["permissions"]["leads.delete"] is False


def test_no_stored_override_is_ever_shown(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.edit", "deny"))
    raw = jwt_client(svc["admin"].user).get(list_url(svc["c1"])).content.decode()
    for word in ("deny", "grant", "effect", "override"):
        assert word not in raw, word


def test_get_effective_many_equals_get_effective_for_every_kind_of_membership(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.delete", "grant"))
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("leads.edit", "deny"))
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    removed = svc["member"](svc["c1"], "removed@example.com", "admin", status="removed")
    everyone = list(CompanyMembership.objects.filter(company=svc["c1"]))
    many = resolver.get_effective_many(everyone)
    assert set(many) == {m.pk for m in everyone}
    for m in everyone:
        assert many[m.pk] == resolver.get_effective(m), m.user.email
    assert not any(many[pending.pk].values.values()) or many[pending.pk].active is False
    assert many[removed.pk].active is False


def test_get_effective_many_reads_the_overrides_once(svc, django_assert_num_queries):
    everyone = list(CompanyMembership.objects.filter(company=svc["c1"]))
    with django_assert_num_queries(1):
        resolver.get_effective_many(everyone)
    admins = [m for m in everyone if m.access_level == "admin"]
    with django_assert_num_queries(0):
        resolver.get_effective_many(admins)
    assert resolver.get_effective_many([]) == {}


# --- job roles ----------------------------------------------------------------------------------------------------


def test_job_roles_active_and_of_this_company_only_sorted_by_name(svc):
    c1 = svc["c1"]
    sales = JobRole.objects.create(company=c1, name="Sales Rep", slug="sales-rep")
    ops = JobRole.objects.create(company=c1, name="Operations Rep", slug="operations-rep")
    old = JobRole.objects.create(company=c1, name="Archived", slug="archived")
    for role in (sales, ops, old):
        assign_job_role(svc["user"], role)
    JobRole.objects.filter(pk=old.pk).update(is_active=False)
    by_id = {r["id"]: r for r in rows(svc["ro"])}
    assert by_id[str(svc["user"].pk)]["job_roles"] == [
        {"id": str(ops.pk), "name": "Operations Rep", "slug": "operations-rep"},
        {"id": str(sales.pk), "name": "Sales Rep", "slug": "sales-rep"},
    ]
    assert by_id[str(svc["admin"].pk)]["job_roles"] == []  # no role: an empty list


# --- who is listed ------------------------------------------------------------------------------------------------


def test_pending_removed_and_disabled_accounts_are_not_listed_and_their_detail_is_404(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    removed = svc["member"](svc["c1"], "removed@example.com", "user", status="removed")
    disabled = svc["member"](svc["c1"], "disabled@example.com", "user")
    User.objects.filter(pk=disabled.user_id).update(is_active=False)
    for caller in (svc["admin"], svc["user"]):
        ids = {r["id"] for r in rows(caller)}
        assert listed(caller)["count"] == 5
        client = jwt_client(caller.user)
        for hidden in (pending, removed, disabled):
            assert str(hidden.pk) not in ids
            response = client.get(detail_url(svc["c1"], hidden))
            assert response.status_code == 404 and response["Cache-Control"] == "no-store"


def test_a_removed_member_disappears_on_the_next_request(svc):
    assert str(svc["ro"].pk) in {r["id"] for r in rows(svc["user"])}
    set_membership_status(SYSTEM, svc["ro"], "removed")
    assert str(svc["ro"].pk) not in {r["id"] for r in rows(svc["user"])}


# --- tenant isolation ------------------------------------------------------------------------------------------------


def test_another_companys_admin_cannot_list_or_fetch_and_gets_404(svc):
    other_admin = svc["member"](svc["c2"], "boss2@example.com", "admin")
    client = jwt_client(other_admin.user)
    for url in (list_url(svc["c1"]), detail_url(svc["c1"], svc["user"])):
        response = client.get(url)
        assert response.status_code == 404 and response["Cache-Control"] == "no-store"


def test_a_member_id_from_another_company_is_404_in_this_companys_url(svc):
    client = jwt_client(svc["admin"].user)
    response = client.get(detail_url(svc["c1"], svc["other"]))
    assert response.status_code == 404
    assert client.get(detail_url(svc["c1"], uuid.uuid4())).status_code == 404


def test_one_person_in_two_companies_sees_each_list_separately(svc):
    second = CompanyMembership.objects.create(company=svc["c2"], user=svc["user"].user, status="active",
                                              access_level="user", joined_at=timezone.now())
    in_one = {r["id"] for r in rows(svc["user"])}
    in_two = {r["id"] for r in rows(second)}
    assert in_two == {str(svc["other"].pk), str(second.pk)}
    assert not in_one & in_two
    assert listed(second)["count"] == 2  # the count is this company's only


def test_a_suspended_company_is_403_and_non_members_404(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    response = jwt_client(svc["admin"].user).get(list_url(svc["c1"]))
    assert response.status_code == 403 and response.json() == {"detail": "This company is suspended."}
    assert jwt_client(svc["admin"].user).get(detail_url(svc["c1"], svc["user"])).status_code == 403
    outsider = User.objects.create_user(email="outsider@example.com", password="pw-12345!x")
    assert jwt_client(outsider).get(list_url(svc["c1"])).status_code == 404
    assert jwt_client(outsider).get(list_url(uuid.uuid4())).status_code == 404


def test_a_pending_or_removed_caller_is_404(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    assert jwt_client(pending.user).get(list_url(svc["c1"])).status_code == 404
    set_membership_status(SYSTEM, svc["user"], "removed")
    assert jwt_client(svc["user"].user).get(list_url(svc["c1"])).status_code == 404


def test_authentication_failures_are_401(svc):
    assert APIClient().get(list_url(svc["c1"])).status_code == 401
    assert jwt_client(svc["user"].user, expired=True).get(list_url(svc["c1"])).status_code == 401
    client = jwt_client(svc["user"].user)
    sessions.revoke_all_sessions(svc["user"].user)
    response = client.get(detail_url(svc["c1"], svc["admin"]))
    assert response.status_code == 401 and response["Cache-Control"] == "no-store"


# --- the detail endpoint ------------------------------------------------------------------------------------------------


def test_the_detail_follows_the_same_visibility_rule(svc):
    target = svc["admin"]
    basic = jwt_client(svc["user"].user).get(detail_url(svc["c1"], target))
    assert basic.status_code == 200 and basic["Cache-Control"] == "no-store" and set(basic.json()) == BASIC
    full = jwt_client(svc["manager"].user).get(detail_url(svc["c1"], target)).json()
    assert set(full) == ACCESS and full["permissions"] == enforced(target)
    own = jwt_client(svc["user"].user).get(detail_url(svc["c1"], svc["user"])).json()
    assert set(own) == BASIC


def test_the_detail_equals_the_list_row(svc):
    for caller in (svc["user"], svc["admin"]):
        for row in rows(caller):
            assert jwt_client(caller.user).get(detail_url(svc["c1"], row["id"])).json() == row


# --- permission changes between requests ---------------------------------------------------------------------------------


def test_granting_and_revoking_manage_access_changes_the_view_on_the_next_request(svc):
    user = svc["user"]
    client = jwt_client(user.user)  # one token: no permission claims in it
    assert set(client.get(list_url(svc["c1"])).json()["results"][0]) == BASIC
    set_permission_override(SYSTEM, user, OverrideSpec("team.manage_access", "grant"))
    assert set(client.get(list_url(svc["c1"])).json()["results"][0]) == ACCESS
    set_permission_override(SYSTEM, user, OverrideSpec("team.manage_access", "deny"))
    assert set(client.get(list_url(svc["c1"])).json()["results"][0]) == BASIC


def test_a_demoted_admin_loses_the_access_view_on_the_next_request(svc):
    client = jwt_client(svc["admin2"].user)
    assert set(client.get(list_url(svc["c1"])).json()["results"][0]) == ACCESS
    change_access_level(SYSTEM, svc["admin2"], "user")
    assert set(client.get(list_url(svc["c1"])).json()["results"][0]) == BASIC


def test_a_target_permission_change_shows_on_the_next_request(svc):
    def scope():
        return next(r for r in rows(svc["admin"]) if r["id"] == str(svc["user"].pk))["permissions"]["leads.scope"]

    assert scope() == "own"
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "all"))
    assert scope() == "all"


# --- paging and order ------------------------------------------------------------------------------------------------


def test_ordered_by_first_name_last_name_email_then_id(svc):
    named(svc)
    order = [(r["first_name"], r["last_name"]) for r in rows(svc["user"])]
    assert order == [("Ada", "Able"), ("Ada", "Zed"), ("Bob", "Young"), ("Cy", "Xu"), ("Dee", "West")]


def test_twenty_five_a_page_and_the_count_is_this_companys(svc):
    for n in range(26):
        svc["member"](svc["c1"], f"extra{n:02d}@example.com", "user")
    for n in range(4):
        svc["member"](svc["c2"], f"elsewhere{n}@example.com", "user")
    client = jwt_client(svc["user"].user)
    first = client.get(list_url(svc["c1"])).json()
    assert first["count"] == 31 and len(first["results"]) == 25 and first["next"] and first["previous"] is None
    second = client.get(first["next"]).json()
    assert len(second["results"]) == 6 and second["next"] is None
    ids = [r["id"] for r in first["results"] + second["results"]]
    assert len(set(ids)) == 31
    assert set(ids) == {str(pk) for pk in CompanyMembership.objects.filter(company=svc["c1"]).values_list("pk", flat=True)}


# --- read only, schema, queries --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_writes_are_405(svc, method):
    client = jwt_client(svc["admin"].user)
    assert getattr(client, method)(list_url(svc["c1"]), {}, format="json").status_code == 405
    response = getattr(client, method)(detail_url(svc["c1"], svc["user"]), {}, format="json")
    assert response.status_code == 405 and response["Cache-Control"] == "no-store"


def test_the_schema_documents_both_shapes_and_jwt_security():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    paths = schema["paths"]
    listing, detail = "/api/v1/companies/{company_id}/members/", "/api/v1/companies/{company_id}/members/{membership_id}/"
    assert set(paths[listing]) == {"get"} and set(paths[detail]) == {"get"}
    for path in (listing, detail):
        assert paths[path]["get"]["security"] == [{"jwtAuth": []}]
    components = schema["components"]["schemas"]
    assert set(components["MemberBasic"]["properties"]) == BASIC
    assert set(components["MemberAccess"]["properties"]) == ACCESS
    one_of = {ref["$ref"].rsplit("/", 1)[1] for ref in components["CompanyMember"]["oneOf"]}
    assert one_of == {"MemberBasic", "MemberAccess"}


def bigger(svc, extra):
    role = JobRole.objects.create(company=svc["c1"], name="Sales Rep", slug="sales-rep")
    for n in range(extra):
        m = svc["member"](svc["c1"], f"extra{n:02d}@example.com", "user")
        assign_job_role(m, role)
        set_permission_override(SYSTEM, m, OverrideSpec("leads.delete", "grant"))


@pytest.mark.parametrize("who, expected", [("user", 6), ("admin", 6), ("manager", 7)])
def test_the_query_count_does_not_grow_with_the_page(svc, who, expected, django_assert_num_queries):
    client = jwt_client(svc[who].user)
    url = list_url(svc["c1"])
    with django_assert_num_queries(expected):
        assert client.get(url).status_code == 200
    bigger(svc, 18)
    with django_assert_num_queries(expected):
        assert len(client.get(url).json()["results"]) == 23
