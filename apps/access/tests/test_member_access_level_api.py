"""
Stage 11.2, step 2: changing another member's access level over the company API.

    PUT /api/v1/companies/{c}/members/{m}/access-level/   {"access_level": "admin" | "user" | "read_only"}

The rules are ``change_access_level``'s (covered at service level since Stage 7); here: that the API
reaches every one of them, the target filter, the audit entry, the no-op, the returned card, what
the next request sees, errors, headers, query counts and the schema.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access import resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import OverrideSpec, set_permission_override
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role

from .drf_support import jwt_client

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CARD_KEYS = {"id", "access_level", "permissions", "overrides"}


def level_url(company, membership):
    return reverse("member-access-level", kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)})


def card_url(company, membership):
    return reverse("member-access", kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)})


def as_(s, who):
    return jwt_client(s[who].user)


def put(s, who, target, level, company="c1", **extra):
    target = s[target] if isinstance(target, str) else target
    return as_(s, who).put(level_url(s[company], target), {"access_level": level, **extra}, format="json")


def outcome(r):
    return r.status_code, r.json().get("code")


def level_of(member):
    return CompanyMembership.objects.get(pk=member.pk).access_level


def entries(member):
    return list(AccessChangeLog.objects.filter(target=member, kind="access_level").order_by("created_at"))


def stored_grant(member, code, value=""):
    """A stored grant made by the system (bypasses who may grant what), e.g. one clamped on Read Only."""
    MembershipPermission.objects.create(
        membership=member, permission=MembershipPermission._meta.get_field("permission").related_model.objects.get(code=code),
        effect="grant", value=value,
    )


# --- success -------------------------------------------------------------------------------------


@pytest.mark.parametrize("old, new", [("user", "read_only"), ("read_only", "user"), ("user", "admin"), ("read_only", "admin")])
def test_an_admin_changes_another_members_level(svc, old, new):
    target = svc["user"] if old == "user" else svc["ro"]
    r = put(svc, "admin", target, new)
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    body = r.json()
    assert set(body) == CARD_KEYS and body["id"] == str(target.pk) and body["access_level"] == new
    assert level_of(target) == new
    fresh = CompanyMembership.objects.get(pk=target.pk)
    assert body["permissions"] == dict(resolver.get_effective(fresh).values)


def test_an_admin_demotes_another_admin(svc):
    r = put(svc, "admin", "admin2", "user")
    assert r.status_code == 200 and level_of(svc["admin2"]) == "user"


def scope_all(member):
    """Read Only sees every lead (leads.scope=all), a User only their own: making a User Read Only
    RAISES lead visibility, so a manager needs leads.scope=all to do it (grant ceiling, Stage 7)."""
    set_permission_override(SYSTEM, member, OverrideSpec("leads.scope", "grant", "all"))


def test_one_audit_entry_with_who_and_what(svc):
    scope_all(svc["manager"])
    put(svc, "manager", "user", "read_only")
    (entry,) = entries(svc["user"])
    assert (entry.old_value, entry.new_value) == ("user", "read_only")
    assert entry.actor_id == svc["manager"].pk and entry.operator_id is None and entry.source == "api"
    assert entry.company_id == svc["c1"].pk


def test_the_same_level_again_succeeds_and_writes_nothing(svc):
    before = AccessChangeLog.objects.count()
    r = put(svc, "admin", "user", "user")
    assert r.status_code == 200 and r.json()["access_level"] == "user"
    assert AccessChangeLog.objects.count() == before


def test_stored_overrides_survive_a_level_change(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("ai.bot", "grant"))
    body = put(svc, "admin", "user", "read_only").json()
    assert body["overrides"] == [{"code": "ai.bot", "effect": "grant", "value": "", "retired": False}]
    assert body["permissions"]["ai.bot"] is False  # Read Only clamp
    body = put(svc, "admin", "user", "user").json()
    assert body["permissions"]["ai.bot"] is True


# --- who may -------------------------------------------------------------------------------------


def test_a_manager_changes_a_user_or_read_only_member(svc):
    scope_all(svc["manager"])
    assert put(svc, "manager", "user", "read_only").status_code == 200
    assert put(svc, "manager", "user", "user").status_code == 200
    assert put(svc, "manager", "ro", "user").status_code == 200


@pytest.mark.parametrize("who", ["admin", "manager", "user", "ro"])
def test_nobody_changes_their_own_level(svc, who):
    target_level = "read_only" if who != "ro" else "user"
    r = put(svc, who, who, target_level)
    assert outcome(r) == (403, "cannot_edit_self") and r["Cache-Control"] == "no-store"
    assert entries(svc[who]) == []


@pytest.mark.parametrize("who", ["user", "ro"])
def test_members_who_do_not_manage_access_are_refused(svc, who):
    target = "ro" if who == "user" else "user"
    assert outcome(put(svc, who, target, "read_only" if target == "user" else "user")) == (403, "not_authorized")


def test_a_read_only_member_with_a_stored_manage_access_grant_is_refused(svc):
    stored_grant(svc["ro"], "team.manage_access")
    assert outcome(put(svc, "ro", "user", "read_only")) == (403, "not_authorized")


def test_the_manager_job_role_grants_nothing(svc):
    assign_job_role(svc["user"], JobRole.objects.create(company=svc["c1"], name="Manager", slug="manager"))
    assert outcome(put(svc, "user", "ro", "user")) == (403, "not_authorized")


def test_only_an_admin_changes_an_admin(svc):
    assert outcome(put(svc, "manager", "admin", "user")) == (403, "only_admin_manages_admin")
    assert level_of(svc["admin"]) == "admin"


def test_only_an_admin_makes_an_admin(svc):
    assert outcome(put(svc, "manager", "user", "admin")) == (403, "only_admin_creates_admin")
    assert level_of(svc["user"]) == "user"


def test_a_manager_cannot_raise_beyond_their_grant_ceiling(svc):
    """A grant stored on a Read Only member is clamped; making them a User would switch it on."""
    stored_grant(svc["ro"], "leads.delete")  # the manager does not hold leads.delete
    r = put(svc, "manager", "ro", "user")
    assert outcome(r) == (403, "exceeds_grant_ceiling")
    assert level_of(svc["ro"]) == "read_only" and entries(svc["ro"]) == []


def test_making_a_user_read_only_raises_lead_visibility_so_the_ceiling_applies(svc):
    r = put(svc, "manager", "user", "read_only")
    assert outcome(r) == (403, "exceeds_grant_ceiling") and level_of(svc["user"]) == "user"
    scope_all(svc["manager"])
    assert put(svc, "manager", "user", "read_only").status_code == 200


def test_within_the_ceiling_the_same_promotion_succeeds(svc):
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec("leads.delete", "grant"))
    stored_grant(svc["ro"], "leads.delete")
    assert put(svc, "manager", "ro", "user").status_code == 200


def test_an_admin_is_not_limited_by_a_ceiling(svc):
    stored_grant(svc["ro"], "leads.delete")
    assert put(svc, "admin", "ro", "user").status_code == 200


def test_losing_manage_access_applies_to_the_next_change(svc):
    from apps.access.services import clear_permission_override

    scope_all(svc["manager"])
    assert put(svc, "manager", "user", "read_only").status_code == 200
    clear_permission_override(SYSTEM, svc["manager"], "team.manage_access")
    assert outcome(put(svc, "manager", "user", "user")) == (403, "not_authorized")


def test_the_last_admin_refusal_is_a_400(svc, monkeypatch):
    """Unreachable through the API (the actor is another active Admin); the mapping is checked."""
    def last_admin(target):
        raise AccessValidationError("last_admin", "A company must keep at least one active Admin.")

    monkeypatch.setattr(services, "_assert_keeps_an_admin", last_admin)
    assert outcome(put(svc, "admin", "admin2", "user")) == (400, "last_admin")
    assert level_of(svc["admin2"]) == "admin"


def test_with_two_admins_one_demoting_the_other_leaves_one(svc):
    assert put(svc, "admin", "admin2", "read_only").status_code == 200
    assert outcome(put(svc, "admin2", "admin", "user")) == (403, "not_authorized")  # now Read Only
    assert outcome(put(svc, "admin", "admin", "user")) == (403, "cannot_edit_self")
    assert CompanyMembership.objects.filter(company=svc["c1"], access_level="admin", status="active").count() == 1


# --- which members -------------------------------------------------------------------------------


def test_pending_removed_disabled_unknown_and_foreign_members_are_not_found(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    removed = svc["member"](svc["c1"], "removed@example.com", "user", status="removed")
    disabled = svc["member"](svc["c1"], "disabled@example.com", "user")
    User.objects.filter(pk=disabled.user_id).update(is_active=False)
    before = AccessChangeLog.objects.count()
    for target in (pending, removed, disabled, svc["other"], uuid.uuid4()):
        r = put(svc, "admin", target, "read_only")
        assert outcome(r) == (404, "member_not_found") and r["Cache-Control"] == "no-store"
    assert AccessChangeLog.objects.count() == before
    assert {level_of(m) for m in (pending, removed, disabled, svc["other"])} == {"user"}


def test_a_company_id_swapped_in_the_url(svc):
    assert put(svc, "admin", "other", "read_only").status_code == 404
    r = as_(svc, "admin").put(level_url(svc["c2"], svc["other"]), {"access_level": "read_only"}, format="json")
    assert r.status_code == 404 and level_of(svc["other"]) == "user"


def test_anonymous_outsiders_and_former_members(svc):
    url = level_url(svc["c1"], svc["user"])
    body = {"access_level": "read_only"}
    assert APIClient().put(url, body, format="json").status_code == 401
    assert as_(svc, "other").put(url, body, format="json").status_code == 404
    removed = svc["member"](svc["c1"], "gone@example.com", "admin", status="removed")
    assert jwt_client(removed.user).put(url, body, format="json").status_code == 404
    assert level_of(svc["user"]) == "user"


def test_a_suspended_company(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    assert put(svc, "admin", "user", "read_only").status_code == 403
    assert level_of(svc["user"]) == "user"


# --- bodies --------------------------------------------------------------------------------------


@pytest.mark.parametrize("body, code", [
    ({"access_level": "superadmin"}, "invalid_access_level"),
    ({"access_level": "Admin"}, "invalid_access_level"),
    ({"access_level": ""}, "invalid_access_level"),
    ({"access_level": None}, "invalid_request"),
    ({"access_level": 1}, "invalid_request"),
    ({}, "invalid_request"),
    ({"access_level": "user", "status": "removed"}, "unknown_field"),
    ({"access_level": "user", "permissions": []}, "unknown_field"),
])
def test_bad_bodies(svc, body, code):
    r = as_(svc, "admin").put(level_url(svc["c1"], svc["user"]), body, format="json")
    assert outcome(r) == (400, code) and r["Cache-Control"] == "no-store"
    assert level_of(svc["user"]) == "user" and entries(svc["user"]) == []


def test_a_body_that_is_not_an_object(svc):
    r = as_(svc, "admin").put(level_url(svc["c1"], svc["user"]), ["admin"], format="json")
    assert outcome(r) == (400, "invalid_request")


# --- what the next request sees ------------------------------------------------------------------


def test_the_change_shows_everywhere_on_the_next_request(svc):
    put(svc, "admin", "user", "read_only")
    me = as_(svc, "user").get(reverse("company-me", kwargs={"company_id": svc["c1"].pk})).json()
    assert me["membership"]["access_level"] == "read_only" and me["permissions"]["leads.edit"] is False
    detail = as_(svc, "admin").get(reverse("member-detail", kwargs={"company_id": svc["c1"].pk, "membership_id": svc["user"].pk}))
    assert detail.json()["access_level"] == "read_only"
    assert as_(svc, "admin").get(card_url(svc["c1"], svc["user"])).json()["access_level"] == "read_only"


def test_a_promoted_member_can_manage_access_at_once(svc):
    assert as_(svc, "user").get(card_url(svc["c1"], svc["ro"])).status_code == 403
    put(svc, "admin", "user", "admin")
    assert as_(svc, "user").get(card_url(svc["c1"], svc["ro"])).status_code == 200
    assert put(svc, "user", "ro", "user").status_code == 200


def test_a_manager_made_read_only_loses_the_right_at_once(svc):
    put(svc, "admin", "manager", "read_only")
    assert outcome(put(svc, "manager", "user", "read_only")) == (403, "not_authorized")
    assert as_(svc, "manager").get(card_url(svc["c1"], svc["user"])).status_code == 403


# --- headers, methods, queries, schema -----------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "post", "patch", "delete"])
def test_only_put(svc, method):
    r = getattr(as_(svc, "admin"), method)(level_url(svc["c1"], svc["user"]), {}, format="json")
    assert r.status_code == 405 and r["Cache-Control"] == "no-store"


def test_queries_do_not_grow_with_the_targets_overrides(svc, django_assert_max_num_queries):
    scope_all(svc["manager"])
    client = as_(svc, "manager")
    url = level_url(svc["c1"], svc["user"])
    client.put(url, {"access_level": "read_only"}, format="json")
    with django_assert_max_num_queries(18) as few:  # measured on SQLite: 18 with 0 or 5 overrides
        client.put(url, {"access_level": "user"}, format="json")
    for code in ("ai.bot", "ai.notes", "ai.settings", "contracts.send", "leads.create"):
        set_permission_override(SYSTEM, svc["user"], OverrideSpec(code, "deny"))
    with django_assert_max_num_queries(len(few.captured_queries)):
        r = client.put(url, {"access_level": "read_only"}, format="json")
    assert r.status_code == 200 and len(r.json()["overrides"]) == 5


def test_a_no_op_reads_but_writes_nothing(svc, django_assert_max_num_queries):
    client = as_(svc, "admin")
    url = level_url(svc["c1"], svc["user"])
    client.put(url, {"access_level": "user"}, format="json")
    with django_assert_max_num_queries(15) as ctx:  # measured on SQLite
        client.put(url, {"access_level": "user"}, format="json")
    writes = [q["sql"] for q in ctx.captured_queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert writes == []


def test_the_schema_documents_the_endpoint():
    paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
    op = paths["/api/v1/companies/{company_id}/members/{membership_id}/access-level/"]
    assert set(op) == {"put"}
    assert set(op["put"]["responses"]) == {"200", "400", "403", "404"}
    assert "AccessLevelChange" in str(op["put"]["requestBody"])
    assert "MemberAccessCard" in str(op["put"]["responses"]["200"])
