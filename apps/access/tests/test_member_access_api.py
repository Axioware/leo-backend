"""
Stage 11.2, step 1: the read side of member access management.

    GET /api/v1/companies/{c}/permissions/catalog/
    GET /api/v1/companies/{c}/members/{m}/access/

The catalog is the registry, the same for everybody. The access card (level, effective permissions,
stored overrides) is for Admins and members whose effective permissions include team.manage_access.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access import registry, resolver
from apps.access.actors import Actor
from apps.access.models import MembershipPermission, Permission
from apps.access.services import OverrideSpec, clear_permission_override, set_permission_override
from apps.accounts.models import Company, CompanyMembership, User

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CARD_KEYS = {"id", "access_level", "permissions", "overrides"}
OVERRIDE_KEYS = {"code", "effect", "value", "retired"}
DEFINITION_KEYS = {
    "code", "module", "action", "name", "kind", "choices", "defaults",
    "admin_only", "admin_grant_only", "read_only_safe",
}


def catalog_url(company):
    return reverse("permission-catalog", kwargs={"company_id": company.pk})


def card_url(company, membership):
    return reverse("member-access", kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)})


def as_(s, who):
    return jwt_client(s[who].user)


def card(s, who, target, company="c1"):
    return as_(s, who).get(card_url(s[company], s[target] if isinstance(target, str) else target))


def grant(member, code, value=""):
    set_permission_override(SYSTEM, member, OverrideSpec(code, "grant", value))


def deny(member, code):
    set_permission_override(SYSTEM, member, OverrideSpec(code, "deny"))


# --- the catalog ---------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "manager", "user", "ro"])
def test_every_member_reads_the_catalog_which_is_the_registry(svc, who):
    r = as_(svc, who).get(catalog_url(svc["c1"]))
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    body = r.json()
    assert [d["code"] for d in body] == [d.code for d in registry.all_definitions()]
    assert all(set(d) == DEFINITION_KEYS for d in body)


def test_catalog_entries_carry_kind_choices_defaults_and_flags(svc):
    by_code = {d["code"]: d for d in as_(svc, "user").get(catalog_url(svc["c1"])).json()}
    scope = by_code["leads.scope"]
    assert scope["kind"] == "choice" and scope["choices"] == ["own", "all"]
    assert scope["defaults"] == {"admin": "all", "user": "own", "read_only": "all"}
    teams = by_code["team.teams"]
    assert teams["kind"] == "boolean" and teams["choices"] == []
    assert teams["defaults"] == {"admin": True, "user": False, "read_only": False}
    assert teams["admin_grant_only"] is True
    assert by_code["team.invites"]["admin_grant_only"] is True  # Stage 11.0
    availability = by_code["team.manage_availability"]  # Stage 11.4 Decision 4
    assert availability["admin_grant_only"] is True and availability["admin_only"] is False
    assert availability["defaults"] == {"admin": True, "user": False, "read_only": False}
    assert by_code["contract_templates.switch"]["admin_only"] is True
    assert by_code["leads.view"]["read_only_safe"] is True
    for d in registry.all_definitions():
        entry = by_code[d.code]
        assert (entry["module"], entry["action"], entry["name"]) == (d.module, d.action, d.name)
        assert entry["defaults"] == {"admin": d.admin, "user": d.user, "read_only": d.read_only}


def test_the_catalog_is_the_same_for_every_company_and_member(svc):
    a = as_(svc, "admin").get(catalog_url(svc["c1"])).json()
    b = as_(svc, "other").get(catalog_url(svc["c2"])).json()
    grant(svc["user"], "leads.delete")  # stored data does not change it
    c = as_(svc, "user").get(catalog_url(svc["c1"])).json()
    assert a == b == c


def test_the_catalog_exposes_no_internal_notes_or_stored_data(svc):
    text = as_(svc, "admin").get(catalog_url(svc["c1"])).content.decode()
    assert "provisional" not in text and "description" not in text and "[P]" not in text
    assert str(svc["c1"].pk) not in text and "is_active" not in text


def test_the_catalog_needs_an_active_member_of_the_company(svc):
    assert APIClient().get(catalog_url(svc["c1"])).status_code == 401
    assert as_(svc, "other").get(catalog_url(svc["c1"])).status_code == 404
    removed = svc["member"](svc["c1"], "gone@example.com", "admin", status="removed")
    assert jwt_client(removed.user).get(catalog_url(svc["c1"])).status_code == 404


def test_the_catalog_reads_nothing_but_the_caller(svc, django_assert_max_num_queries):
    client = as_(svc, "user")
    client.get(catalog_url(svc["c1"]))
    with django_assert_max_num_queries(2):  # sign-in user, tenant; the registry is in memory
        assert client.get(catalog_url(svc["c1"])).status_code == 200


# --- the access card: who may read it --------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "admin2", "manager"])
def test_admins_and_access_managers_read_a_card(svc, who):
    r = card(svc, who, "user")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    body = r.json()
    assert set(body) == CARD_KEYS
    assert body["id"] == str(svc["user"].pk) and body["access_level"] == "user"


@pytest.mark.parametrize("who", ["user", "ro"])
def test_members_who_do_not_manage_access_are_refused(svc, who):
    r = card(svc, who, "admin")
    assert r.status_code == 403 and r.json() == {"detail": r.json()["detail"], "code": "not_authorized"}
    assert r["Cache-Control"] == "no-store"


def test_the_refusal_comes_before_the_lookup(svc):
    """A non-manager learns nothing about ids: a real member, a stranger and garbage answer alike."""
    for target in (svc["admin"], svc["other"], uuid.uuid4()):
        assert (card(svc, "user", target).status_code, card(svc, "user", target).json()["code"]) == (403, "not_authorized")


def test_a_read_only_member_with_a_stored_manage_access_grant_is_still_refused(svc):
    MembershipPermission.objects.create(
        membership=svc["ro"], permission=svc["catalog"]["team.manage_access"], effect="grant"
    )
    assert card(svc, "ro", "user").status_code == 403  # the Read Only clamp


def test_a_job_role_gives_nothing(svc):
    from apps.accounts.models import JobRole
    from apps.accounts.services import assign_job_role

    assign_job_role(svc["user"], JobRole.objects.create(company=svc["c1"], name="Manager", slug="manager"))
    assert card(svc, "user", "ro").status_code == 403


def test_losing_or_gaining_manage_access_applies_on_the_next_request(svc):
    assert card(svc, "manager", "user").status_code == 200
    clear_permission_override(SYSTEM, svc["manager"], "team.manage_access")
    assert card(svc, "manager", "user").status_code == 403
    grant(svc["user"], "team.manage_access")
    assert card(svc, "user", "ro").status_code == 200


def test_a_demoted_admin_loses_the_card_on_the_next_request(svc):
    assert card(svc, "admin2", "user").status_code == 200
    CompanyMembership.objects.filter(pk=svc["admin2"].pk).update(access_level="user")
    assert card(svc, "admin2", "user").status_code == 403


def test_a_manager_may_read_their_own_card(svc):
    body = card(svc, "manager", "manager").json()
    assert body["permissions"]["team.manage_access"] is True
    assert body["overrides"] == [{"code": "team.manage_access", "effect": "grant", "value": "", "retired": False}]


# --- the access card: which members ------------------------------------------------------------------


def test_pending_removed_disabled_unknown_and_foreign_members_are_not_found(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    removed = svc["member"](svc["c1"], "removed@example.com", "user", status="removed")
    disabled = svc["member"](svc["c1"], "disabled@example.com", "user")
    User.objects.filter(pk=disabled.user_id).update(is_active=False)
    for target in (pending, removed, disabled, svc["other"], uuid.uuid4()):
        r = card(svc, "admin", target)
        assert (r.status_code, r.json()["code"]) == (404, "member_not_found"), target
        assert r["Cache-Control"] == "no-store"


def test_a_company_id_swapped_in_the_url(svc):
    """c2's member through c1's URL is not found; c1's admin through c2's URL is not a member there."""
    assert card(svc, "admin", "other").status_code == 404
    assert as_(svc, "admin").get(card_url(svc["c2"], svc["other"])).status_code == 404
    assert as_(svc, "admin").get(card_url(svc["c2"], svc["user"])).status_code == 404


def test_anonymous_outsiders_and_former_members(svc):
    url = card_url(svc["c1"], svc["user"])
    assert APIClient().get(url).status_code == 401
    assert as_(svc, "other").get(url).status_code == 404
    removed = svc["member"](svc["c1"], "gone@example.com", "admin", status="removed")
    assert jwt_client(removed.user).get(url).status_code == 404


def test_a_suspended_company(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    assert card(svc, "admin", "user").status_code == 403
    assert as_(svc, "admin").get(catalog_url(svc["c1"])).status_code == 403


# --- the access card: what it shows ------------------------------------------------------------------


def test_effective_permissions_are_the_resolvers(svc):
    grant(svc["user"], "leads.scope", "all")
    deny(svc["user"], "leads.edit")
    grant(svc["user"], "ai.bot")
    for target in ("admin", "user", "ro", "manager"):
        member = CompanyMembership.objects.get(pk=svc[target].pk)
        assert card(svc, "admin", target).json()["permissions"] == dict(resolver.get_effective(member).values)


def test_stored_overrides_are_listed_by_code_with_their_values(svc):
    grant(svc["user"], "leads.scope", "all")
    deny(svc["user"], "leads.edit")
    grant(svc["user"], "ai.bot")
    body = card(svc, "manager", "user").json()
    assert body["overrides"] == [
        {"code": "ai.bot", "effect": "grant", "value": "", "retired": False},
        {"code": "leads.edit", "effect": "deny", "value": "", "retired": False},
        {"code": "leads.scope", "effect": "grant", "value": "all", "retired": False},
    ]
    assert all(set(o) == OVERRIDE_KEYS for o in body["overrides"])
    p = body["permissions"]
    assert p["leads.scope"] == "all" and p["leads.edit"] is False and p["ai.bot"] is True


def test_a_member_without_overrides_shows_the_defaults(svc):
    body = card(svc, "admin", "ro").json()
    assert body["overrides"] == []
    assert body["permissions"] == {d.code: d.read_only for d in registry.all_definitions()}


def test_read_only_overrides_are_shown_but_clamped(svc):
    MembershipPermission.objects.create(
        membership=svc["ro"], permission=svc["catalog"]["leads.delete"], effect="grant"
    )
    body = card(svc, "admin", "ro").json()
    assert body["overrides"] == [{"code": "leads.delete", "effect": "grant", "value": "", "retired": False}]
    assert body["permissions"]["leads.delete"] is False


def test_an_admins_card_shows_stored_rows_that_have_no_effect(svc):
    MembershipPermission.objects.create(
        membership=svc["admin2"], permission=svc["catalog"]["leads.delete"], effect="deny"
    )
    body = card(svc, "admin", "admin2").json()
    assert body["access_level"] == "admin"
    assert body["overrides"] == [{"code": "leads.delete", "effect": "deny", "value": "", "retired": False}]
    assert all(v == d.admin for d in registry.all_definitions() for k, v in body["permissions"].items() if k == d.code)


def test_a_retired_permission_is_shown_as_retired_and_has_no_effect(svc):
    grant(svc["user"], "ai.bot")
    Permission.objects.filter(code="ai.bot").update(is_active=False)
    body = card(svc, "admin", "user").json()
    assert body["overrides"] == [{"code": "ai.bot", "effect": "grant", "value": "", "retired": True}]
    assert body["permissions"]["ai.bot"] is False


def test_another_companys_overrides_never_appear(svc):
    grant(svc["other"], "leads.delete")
    assert card(svc, "admin", "user").json()["overrides"] == []


def test_the_card_changes_nothing(svc):
    from apps.access.models import AccessChangeLog

    grant(svc["user"], "ai.bot")
    before = (AccessChangeLog.objects.count(), MembershipPermission.objects.count(),
              CompanyMembership.objects.get(pk=svc["user"].pk).access_level)
    card(svc, "admin", "user")
    assert before == (AccessChangeLog.objects.count(), MembershipPermission.objects.count(),
                      CompanyMembership.objects.get(pk=svc["user"].pk).access_level)


def test_the_card_does_not_grow_with_overrides(svc, django_assert_max_num_queries):
    client = as_(svc, "manager")
    client.get(card_url(svc["c1"], svc["user"]))
    with django_assert_max_num_queries(5) as few:  # sign-in, tenant, caller's overrides, member, its overrides
        client.get(card_url(svc["c1"], svc["user"]))
    for code in ("ai.bot", "ai.notes", "ai.settings", "leads.delete", "contracts.send", "leads.edit"):
        grant(svc["user"], code) if code != "leads.edit" else deny(svc["user"], code)
    with django_assert_max_num_queries(len(few.captured_queries)):
        assert len(client.get(card_url(svc["c1"], svc["user"])).json()["overrides"]) == 6


def test_an_admin_caller_needs_no_override_query_of_their_own(svc, django_assert_max_num_queries):
    client = as_(svc, "admin")
    client.get(card_url(svc["c1"], svc["user"]))
    with django_assert_max_num_queries(4):  # sign-in, tenant, member, its overrides
        client.get(card_url(svc["c1"], svc["user"]))


# --- methods and schema --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_both_endpoints_are_read_only(svc, method):
    for path in (catalog_url(svc["c1"]), card_url(svc["c1"], svc["user"])):
        r = getattr(as_(svc, "admin"), method)(path, {}, format="json")
        assert r.status_code == 405 and r["Cache-Control"] == "no-store"


def test_the_schema_documents_both_endpoints():
    paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
    catalog = paths["/api/v1/companies/{company_id}/permissions/catalog/"]
    assert set(catalog) == {"get"} and "PermissionDefinition" in str(catalog["get"]["responses"]["200"])
    access = paths["/api/v1/companies/{company_id}/members/{membership_id}/access/"]
    assert set(access) == {"get"}
    assert set(access["get"]["responses"]) == {"200", "403", "404"}
    assert "MemberAccessCard" in str(access["get"]["responses"]["200"])
