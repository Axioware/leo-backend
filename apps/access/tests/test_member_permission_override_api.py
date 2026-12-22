"""
Stage 11.2, step 3: one stored permission override of another member over the company API.

    PUT    /api/v1/companies/{c}/members/{m}/permissions/{code}/   {"effect": "grant" | "deny", "value": ""}
    DELETE /api/v1/companies/{c}/members/{m}/permissions/{code}/

The rules are the override services' (Stage 7 and 8.1 service tests); here: that the API reaches
each of them, the target filter, the audit entries, no-ops, the returned card, what the next request
sees, bodies, headers, query counts and the schema.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access import resolver
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, clear_permission_override, set_permission_override
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CARD_KEYS = {"id", "access_level", "permissions", "overrides"}


def url(company, membership, code):
    return reverse("member-permission-override", kwargs={
        "company_id": company.pk, "membership_id": getattr(membership, "pk", membership), "code": code})


def card_url(company, membership):
    return reverse("member-access", kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)})


def as_(s, who):
    return jwt_client(s[who].user)


def target_of(s, target):
    return s[target] if isinstance(target, str) else target


def put(s, who, target, code, effect="grant", value="", company="c1", **extra):
    body = {"effect": effect, "value": value, **extra}
    return as_(s, who).put(url(s[company], target_of(s, target), code), body, format="json")


def delete(s, who, target, code, company="c1"):
    return as_(s, who).delete(url(s[company], target_of(s, target), code))


def outcome(r):
    return r.status_code, r.json().get("code")


def stored(member):
    return {code: (effect, value) for code, effect, value in
            MembershipPermission.objects.filter(membership=member).values_list("permission__code", "effect", "value")}


def log(member):
    return [(e.kind, e.permission.code if e.permission_id else None, e.old_value, e.new_value)
            for e in AccessChangeLog.objects.filter(target=member).exclude(kind="created").order_by("created_at", "sequence")]


def effective(member):
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=member.pk)).values)


def raw_grant(member, code, value=""):
    """A stored row made directly (bypasses who may grant what)."""
    MembershipPermission.objects.create(membership=member, permission=Permission.objects.get(code=code),
                                        effect="grant", value=value)


# --- setting, changing, clearing ---------------------------------------------------------------


def test_an_admin_grants_a_boolean_permission(svc):
    r = put(svc, "admin", "user", "ai.bot")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    body = r.json()
    assert set(body) == CARD_KEYS and body["id"] == str(svc["user"].pk)
    assert body["overrides"] == [{"code": "ai.bot", "effect": "grant", "value": "", "retired": False}]
    assert body["permissions"]["ai.bot"] is True and body["permissions"] == effective(svc["user"])
    assert log(svc["user"]) == [("grant", "ai.bot", "", "grant")]


def test_an_admin_denies_a_default_permission(svc):
    body = put(svc, "admin", "user", "leads.edit", "deny").json()
    assert body["permissions"]["leads.edit"] is False
    assert stored(svc["user"]) == {"leads.edit": ("deny", "")}
    assert log(svc["user"]) == [("deny", "leads.edit", "", "deny")]


def test_a_choice_permission_takes_one_of_its_choices(svc):
    body = put(svc, "admin", "user", "leads.scope", "grant", "all").json()
    assert body["permissions"]["leads.scope"] == "all"
    assert log(svc["user"]) == [("grant", "leads.scope", "", "grant:all")]
    body = put(svc, "admin", "user", "leads.scope", "deny").json()
    assert body["permissions"]["leads.scope"] == "own"
    assert log(svc["user"])[-1] == ("deny", "leads.scope", "grant:all", "deny")


def test_changing_an_override_is_one_entry_with_old_and_new(svc):
    put(svc, "admin", "user", "ai.bot")
    put(svc, "admin", "user", "ai.bot", "deny")
    assert stored(svc["user"]) == {"ai.bot": ("deny", "")}
    assert log(svc["user"]) == [("grant", "ai.bot", "", "grant"), ("deny", "ai.bot", "grant", "deny")]


def test_clearing_returns_204_and_goes_back_to_the_default(svc):
    put(svc, "admin", "user", "leads.edit", "deny")
    r = delete(svc, "admin", "user", "leads.edit")
    assert r.status_code == 204 and r["Cache-Control"] == "no-store" and not r.content
    assert stored(svc["user"]) == {} and effective(svc["user"])["leads.edit"] is True
    assert log(svc["user"])[-1] == ("cleared", "leads.edit", "deny", "")


def test_the_entry_names_actor_target_company_and_source(svc):
    put(svc, "manager", "user", "leads.edit", "deny")
    entry = AccessChangeLog.objects.get(target=svc["user"], kind="deny")
    assert (entry.actor_id, entry.operator_id, entry.source, entry.company_id) == (
        svc["manager"].pk, None, "api", svc["c1"].pk)


def test_setting_what_is_stored_again_writes_nothing(svc):
    put(svc, "admin", "user", "leads.scope", "grant", "all")
    before = AccessChangeLog.objects.count()
    r = put(svc, "admin", "user", "leads.scope", "grant", "all")
    assert r.status_code == 200 and r.json()["permissions"]["leads.scope"] == "all"
    assert AccessChangeLog.objects.count() == before


def test_clearing_what_is_not_stored_is_a_204_that_writes_nothing(svc):
    before = AccessChangeLog.objects.count()
    assert delete(svc, "admin", "user", "ai.bot").status_code == 204
    assert delete(svc, "admin", "user", "ai.bot").status_code == 204
    assert AccessChangeLog.objects.count() == before


def test_other_overrides_are_left_alone(svc):
    put(svc, "admin", "user", "ai.bot")
    put(svc, "admin", "user", "leads.edit", "deny")
    delete(svc, "admin", "user", "ai.bot")
    assert stored(svc["user"]) == {"leads.edit": ("deny", "")}


def test_overrides_survive_level_changes(svc):
    put(svc, "admin", "user", "ai.bot")
    change_access_level(Actor.api(svc["admin"]), svc["user"], "read_only")
    assert stored(svc["user"]) == {"ai.bot": ("grant", "")} and effective(svc["user"])["ai.bot"] is False
    change_access_level(Actor.api(svc["admin"]), svc["user"], "user")
    assert effective(svc["user"])["ai.bot"] is True


# --- who may -------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "manager", "user", "ro"])
def test_nobody_changes_their_own_permissions(svc, who):
    assert outcome(put(svc, who, who, "leads.edit", "deny")) == (403, "cannot_edit_self")
    r = delete(svc, who, who, "leads.edit")
    assert outcome(r) == (403, "cannot_edit_self") and r["Cache-Control"] == "no-store"
    assert log(svc[who]) == []


@pytest.mark.parametrize("who", ["user", "ro"])
def test_members_who_do_not_manage_access_are_refused(svc, who):
    target = "ro" if who == "user" else "user"
    assert outcome(put(svc, who, target, "leads.view", "deny")) == (403, "not_authorized")
    assert outcome(delete(svc, who, target, "leads.view")) == (403, "not_authorized")


def test_a_read_only_member_with_a_stored_manage_access_grant_is_refused(svc):
    raw_grant(svc["ro"], "team.manage_access")
    assert outcome(put(svc, "ro", "user", "leads.edit", "deny")) == (403, "not_authorized")


def test_the_manager_job_role_grants_nothing(svc):
    assign_job_role(svc["user"], JobRole.objects.create(company=svc["c1"], name="Manager", slug="manager"))
    assert outcome(put(svc, "user", "ro", "leads.view", "deny")) == (403, "not_authorized")


def test_a_manager_sets_and_clears_within_their_own_access(svc):
    assert put(svc, "manager", "user", "leads.edit", "deny").status_code == 200
    assert delete(svc, "manager", "user", "leads.edit").status_code == 204  # back to what they hold
    assert stored(svc["user"]) == {}


def test_a_manager_cannot_grant_what_they_do_not_hold(svc):
    r = put(svc, "manager", "user", "leads.delete")
    assert outcome(r) == (403, "exceeds_grant_ceiling") and stored(svc["user"]) == {}


def test_a_manager_cannot_raise_a_choice_above_their_own(svc):
    assert outcome(put(svc, "manager", "user", "leads.scope", "grant", "all")) == (403, "exceeds_grant_ceiling")
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("leads.scope", "grant", "all"))
    assert put(svc, "manager", "user", "leads.scope", "grant", "all").status_code == 200


def test_a_manager_cannot_clear_a_deny_on_something_they_do_not_hold(svc):
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("leads.create", "deny"))
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.create", "deny"))
    assert outcome(delete(svc, "manager", "user", "leads.create")) == (403, "exceeds_grant_ceiling")
    assert stored(svc["user"]) == {"leads.create": ("deny", "")}


def test_admin_grant_only_permissions_are_an_admins_to_grant(svc):
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("team.invites", "grant"))  # the manager holds it
    assert outcome(put(svc, "manager", "user", "team.invites")) == (403, "only_admin_grants")
    assert put(svc, "admin", "user", "team.invites").status_code == 200
    assert put(svc, "manager", "user", "team.invites", "deny").status_code == 200  # lowering is free


def test_manage_availability_is_an_admins_to_grant(svc):
    """Stage 11.4 Decision 4."""
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("team.manage_availability", "grant"))
    assert outcome(put(svc, "manager", "user", "team.manage_availability")) == (403, "only_admin_grants")
    assert put(svc, "admin", "user", "team.manage_availability").status_code == 200
    assert put(svc, "manager", "user", "team.manage_availability", "deny").status_code == 200


def test_admin_only_permissions_cannot_be_granted_to_anyone_but_admins(svc):
    assert outcome(put(svc, "admin", "user", "contract_templates.switch")) == (400, "permission_admin_only")


def test_only_an_admin_manages_an_admin_and_admins_take_no_overrides(svc):
    assert outcome(put(svc, "manager", "admin", "leads.edit", "deny")) == (403, "only_admin_manages_admin")
    assert outcome(put(svc, "admin", "admin2", "leads.edit", "deny")) == (400, "admin_overrides_not_allowed")
    assert stored(svc["admin2"]) == {}


def test_an_admin_may_clear_a_leftover_row_of_another_admin(svc):
    raw_grant(svc["admin2"], "ai.bot")
    assert delete(svc, "admin", "admin2", "ai.bot").status_code == 204 and stored(svc["admin2"]) == {}


def test_read_only_targets_take_only_read_only_safe_grants(svc):
    assert outcome(put(svc, "admin", "ro", "leads.delete")) == (400, "read_only_clamp")
    assert put(svc, "admin", "ro", "leads.view", "deny").status_code == 200  # denying is fine
    assert put(svc, "admin", "ro", "leads.scope", "grant", "all").status_code == 200  # read-only safe


def test_losing_manage_access_applies_on_the_next_request(svc):
    assert put(svc, "manager", "user", "leads.edit", "deny").status_code == 200
    clear_permission_override(SYSTEM, svc["manager"], "team.manage_access")
    assert outcome(put(svc, "manager", "user", "leads.view", "deny")) == (403, "not_authorized")


# --- which permissions and values ------------------------------------------------------------------


@pytest.mark.parametrize("code, effect, value", [
    ("ai.bot", "grant", "yes"),          # a boolean grant carries no value
    ("ai.bot", "deny", "x"),             # a deny carries no value
    ("leads.scope", "grant", ""),        # a choice grant needs a choice
    ("leads.scope", "grant", "every"),   # not one of its choices
    ("leads.scope", "deny", "all"),
])
def test_invalid_effect_and_value_combinations(svc, code, effect, value):
    r = put(svc, "admin", "user", code, effect, value)
    assert outcome(r) == (400, "invalid_override_value") and stored(svc["user"]) == {}


def test_unknown_permissions_are_refused(svc):
    assert outcome(put(svc, "admin", "user", "made.up")) == (400, "unknown_permission")
    assert outcome(delete(svc, "admin", "user", "made.up")) == (400, "unknown_permission")
    assert outcome(put(svc, "admin", "user", "not a code")) == (400, "unknown_permission")


def test_a_retired_permission_cannot_be_set_but_its_row_can_be_cleared(svc):
    put(svc, "admin", "user", "ai.bot")
    Permission.objects.filter(code="ai.bot").update(is_active=False)
    assert outcome(put(svc, "admin", "user", "ai.bot", "deny")) == (400, "permission_retired")
    assert delete(svc, "admin", "user", "ai.bot").status_code == 204
    assert stored(svc["user"]) == {} and log(svc["user"])[-1] == ("cleared", "ai.bot", "grant", "")


# --- which members -------------------------------------------------------------------------------


def test_pending_removed_disabled_unknown_and_foreign_members_are_not_found(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    removed = svc["member"](svc["c1"], "removed@example.com", "user", status="removed")
    disabled = svc["member"](svc["c1"], "disabled@example.com", "user")
    User.objects.filter(pk=disabled.user_id).update(is_active=False)
    before = AccessChangeLog.objects.count()
    for target in (pending, removed, disabled, svc["other"], uuid.uuid4()):
        r = put(svc, "admin", target, "ai.bot")
        assert outcome(r) == (404, "member_not_found") and r["Cache-Control"] == "no-store"
        assert outcome(delete(svc, "admin", target, "ai.bot")) == (404, "member_not_found")
    assert AccessChangeLog.objects.count() == before and MembershipPermission.objects.count() == 1  # the manager's


def test_a_company_id_swapped_in_the_url(svc):
    assert put(svc, "admin", "other", "ai.bot").status_code == 404
    r = as_(svc, "admin").put(url(svc["c2"], svc["other"], "ai.bot"), {"effect": "grant"}, format="json")
    assert r.status_code == 404 and stored(svc["other"]) == {}


def test_anonymous_outsiders_and_former_members(svc):
    path = url(svc["c1"], svc["user"], "ai.bot")
    assert APIClient().put(path, {"effect": "grant"}, format="json").status_code == 401
    assert APIClient().delete(path).status_code == 401
    assert as_(svc, "other").put(path, {"effect": "grant"}, format="json").status_code == 404
    removed = svc["member"](svc["c1"], "gone@example.com", "admin", status="removed")
    assert jwt_client(removed.user).delete(path).status_code == 404
    assert stored(svc["user"]) == {}


def test_a_suspended_company(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    assert put(svc, "admin", "user", "ai.bot").status_code == 403
    assert delete(svc, "admin", "user", "ai.bot").status_code == 403


# --- bodies --------------------------------------------------------------------------------------


@pytest.mark.parametrize("body, code", [
    ({"effect": "allow"}, "invalid_override_value"),
    ({"effect": ""}, "invalid_override_value"),
    ({"effect": "grant", "value": "x" * 51}, "invalid_override_value"),
    ({}, "invalid_request"),
    ({"effect": None}, "invalid_request"),
    ({"effect": "grant", "value": None}, "invalid_request"),
    ({"effect": "grant", "value": 1}, "invalid_request"),
    ({"effect": "grant", "code": "leads.delete"}, "unknown_field"),
    ({"effect": "grant", "granted_by": "x"}, "unknown_field"),
])
def test_bad_bodies(svc, body, code):
    r = as_(svc, "admin").put(url(svc["c1"], svc["user"], "ai.bot"), body, format="json")
    assert outcome(r) == (400, code) and r["Cache-Control"] == "no-store"
    assert stored(svc["user"]) == {}


def test_value_may_be_left_out(svc):
    r = as_(svc, "admin").put(url(svc["c1"], svc["user"], "ai.bot"), {"effect": "grant"}, format="json")
    assert r.status_code == 200 and stored(svc["user"]) == {"ai.bot": ("grant", "")}


def test_a_body_that_is_not_an_object(svc):
    r = as_(svc, "admin").put(url(svc["c1"], svc["user"], "ai.bot"), ["grant"], format="json")
    assert outcome(r) == (400, "invalid_request")


# --- what the next request sees ------------------------------------------------------------------


def test_the_member_sees_it_on_their_next_request(svc):
    me_url = reverse("company-me", kwargs={"company_id": svc["c1"].pk})
    assert as_(svc, "user").get(me_url).json()["permissions"]["ai.bot"] is False
    put(svc, "admin", "user", "ai.bot")
    assert as_(svc, "user").get(me_url).json()["permissions"]["ai.bot"] is True
    delete(svc, "admin", "user", "ai.bot")
    assert as_(svc, "user").get(me_url).json()["permissions"]["ai.bot"] is False


def test_granting_manage_access_lets_the_member_manage_at_once(svc):
    assert as_(svc, "user").get(card_url(svc["c1"], svc["ro"])).status_code == 403
    put(svc, "admin", "user", "team.manage_access")
    assert as_(svc, "user").get(card_url(svc["c1"], svc["ro"])).status_code == 200
    delete(svc, "admin", "user", "team.manage_access")
    assert outcome(put(svc, "user", "ro", "leads.view", "deny")) == (403, "not_authorized")


def test_the_card_and_members_list_show_it(svc):
    put(svc, "admin", "user", "leads.scope", "grant", "all")
    card = as_(svc, "manager").get(card_url(svc["c1"], svc["user"])).json()
    assert card["overrides"] == [{"code": "leads.scope", "effect": "grant", "value": "all", "retired": False}]
    detail = as_(svc, "admin").get(reverse("member-detail", kwargs={"company_id": svc["c1"].pk, "membership_id": svc["user"].pk}))
    assert detail.json()["permissions"]["leads.scope"] == "all"


# --- methods, queries, schema --------------------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "post", "patch"])
def test_only_put_and_delete(svc, method):
    r = getattr(as_(svc, "admin"), method)(url(svc["c1"], svc["user"], "ai.bot"), {}, format="json")
    assert r.status_code == 405 and r["Cache-Control"] == "no-store"


def test_put_queries_do_not_grow_with_stored_overrides(svc, django_assert_max_num_queries):
    client = as_(svc, "manager")
    path = url(svc["c1"], svc["user"], "leads.edit")
    client.put(path, {"effect": "deny"}, format="json")
    client.delete(path)
    with django_assert_max_num_queries(22) as few:  # measured on SQLite
        client.put(path, {"effect": "deny"}, format="json")
    measured = len(few.captured_queries)  # now: the next request clears the connection's query log
    client.delete(path)
    for code in ("ai.bot", "ai.notes", "ai.settings", "contracts.send", "leads.create"):
        set_permission_override(SYSTEM, svc["user"], OverrideSpec(code, "deny"))
    with django_assert_max_num_queries(measured):
        r = client.put(path, {"effect": "deny"}, format="json")
    assert r.status_code == 200 and len(r.json()["overrides"]) == 6


def test_delete_queries_do_not_grow_with_stored_overrides(svc, django_assert_max_num_queries):
    client = as_(svc, "manager")
    path = url(svc["c1"], svc["user"], "leads.edit")
    client.put(path, {"effect": "deny"}, format="json")
    with django_assert_max_num_queries(21) as few:  # measured on SQLite
        client.delete(path)
    measured = len(few.captured_queries)  # now: the next request clears the connection's query log
    for code in ("ai.bot", "ai.notes", "ai.settings", "contracts.send", "leads.create"):
        set_permission_override(SYSTEM, svc["user"], OverrideSpec(code, "deny"))
    client.put(path, {"effect": "deny"}, format="json")
    with django_assert_max_num_queries(measured):
        assert client.delete(path).status_code == 204


def test_no_ops_write_nothing(svc, django_assert_max_num_queries):
    client = as_(svc, "admin")
    path = url(svc["c1"], svc["user"], "ai.bot")
    client.put(path, {"effect": "grant"}, format="json")
    for request in (lambda: client.put(path, {"effect": "grant"}, format="json"),
                    lambda: client.delete(url(svc["c1"], svc["user"], "ai.notes"))):
        with django_assert_max_num_queries(16) as ctx:  # measured on SQLite
            request()
        writes = [q["sql"] for q in ctx.captured_queries
                  if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
        assert writes == []


def test_the_schema_documents_both_methods():
    paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
    op = paths["/api/v1/companies/{company_id}/members/{membership_id}/permissions/{code}/"]
    assert set(op) == {"put", "delete"}
    assert set(op["put"]["responses"]) == {"200", "400", "403", "404"}
    assert "PermissionOverrideSet" in str(op["put"]["requestBody"])
    assert "MemberAccessCard" in str(op["put"]["responses"]["200"])
    assert set(op["delete"]["responses"]) == {"204", "400", "403", "404"}
