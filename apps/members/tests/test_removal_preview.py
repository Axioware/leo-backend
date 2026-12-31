"""
Stage 11.3, Phase 1: the removal preview.

    GET /api/v1/companies/{c}/members/{m}/removal/

Admins only. It lists what the member holds, the handover choices and a version of that state.
It writes nothing.
"""

import re
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.access.actors import Actor
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, clear_permission_override, set_permission_override
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role, unassign_job_role
from apps.invitations.models import Invitation
from apps.invitations.services import create_invitation, resend_invitation, revoke_invitation
from apps.members import removal
from apps.teams.models import TeamChangeLog, TeamMembership
from apps.teams.services import add_member, create_team, remove_member, rename_team

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
PREVIEW_KEYS = {"member", "blockers", "holdings", "not_yet_supported", "handover_options", "version"}
MEMBER_KEYS = {"id", "first_name", "last_name", "email", "access_level", "account_active", "joined_at"}
HOLDING_KEYS = {"teams", "job_roles", "overrides", "sent_invitations", "handoff_defaults", "deals", "phone_lines",
                "report_credit"}  # handoff_defaults: D2.2c-3 H5
INVITATION_KEYS = {"id", "email", "access_level", "expires_at"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def url(company, membership):
    return reverse(
        "member-removal",
        kwargs={"company_id": company.pk, "membership_id": getattr(membership, "pk", membership)},
    )


def preview(s, who, target, company="c1"):
    target = s[target] if isinstance(target, str) else target
    return jwt_client(s[who].user).get(url(s[company], target))


def body(s, target, who="admin"):
    r = preview(s, who, target)
    assert r.status_code == 200, r.content
    return r.json()


def version(s, target):
    return body(s, target)["version"]


def outcome(r):
    return r.status_code, r.json().get("code")


def role(s, slug, active=True):
    return JobRole.objects.create(company=s["c1"], name=slug.title(), slug=slug, is_active=active)


def invite(s, inviter, email, **kwargs):
    return create_invitation(Actor.api(s[inviter]), s["c1"].pk, email, **kwargs).invitation


# --- permission and tenancy ----------------------------------------------------------------------


def test_an_admin_gets_the_preview_with_no_store(svc):
    r = preview(svc, "admin", "user")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    data = r.json()
    assert set(data) == PREVIEW_KEYS
    assert set(data["member"]) == MEMBER_KEYS and set(data["holdings"]) == HOLDING_KEYS
    assert data["member"]["id"] == str(svc["user"].pk)
    assert data["member"]["email"] == "user@example.com" and data["member"]["access_level"] == "user"
    assert data["member"]["account_active"] is True


@pytest.mark.parametrize("who", ["manager", "user", "ro"])
def test_non_admins_are_refused_even_with_team_manage_access(svc, who):
    r = preview(svc, who, "user")
    assert outcome(r) == (403, "not_authorized") and r["Cache-Control"] == "no-store"


@pytest.mark.parametrize("target", ["unknown", "other", "self"])
def test_a_non_admin_is_refused_before_any_lookup(svc, target):
    """Same answer for an unknown id, another company's member and themselves: nothing to probe."""
    ids = {"unknown": uuid.uuid4(), "other": svc["other"].pk, "self": svc["manager"].pk}
    assert outcome(preview(svc, "manager", ids[target])) == (403, "not_authorized")


@pytest.mark.parametrize("status_", ["pending", "removed"])
def test_pending_and_removed_targets_are_not_found(svc, status_):
    target = svc["member"](svc["c1"], f"{status_}@example.com", "user", status=status_)
    r = preview(svc, "admin", target)
    assert outcome(r) == (404, "member_not_found") and r["Cache-Control"] == "no-store"


def test_unknown_and_other_company_members_are_not_found(svc):
    assert outcome(preview(svc, "admin", uuid.uuid4())) == (404, "member_not_found")
    assert outcome(preview(svc, "admin", svc["other"])) == (404, "member_not_found")


def test_the_url_company_scopes_the_lookup(svc):
    """An Admin of company one cannot read company two through either URL."""
    assert preview(svc, "admin", "other", company="c2").status_code == 404  # not a member there
    other_admin = svc["member"](svc["c2"], "admin-b@example.com", "admin")
    r = jwt_client(other_admin.user).get(url(svc["c2"], svc["user"]))
    assert outcome(r) == (404, "member_not_found")


def test_a_removed_or_disabled_caller_is_shut_out_by_the_tenant_check(svc):
    caller = svc["admin2"]
    User.objects.filter(pk=caller.user_id).update(is_active=False)
    assert jwt_client(caller.user).get(url(svc["c1"], svc["user"])).status_code == 401
    other = svc["member"](svc["c1"], "gone@example.com", "admin", status="removed")
    assert jwt_client(other.user).get(url(svc["c1"], svc["user"])).status_code == 404


def test_a_suspended_company_is_refused(svc):
    svc["c1"].status = "suspended"
    svc["c1"].save()
    assert preview(svc, "admin", "user").status_code == 403


def test_a_member_with_a_disabled_account_can_be_previewed(svc):
    """D6: removal is how a disabled account is cleaned up, so the preview must open."""
    User.objects.filter(pk=svc["user"].user_id).update(is_active=False)
    assert body(svc, "user")["member"]["account_active"] is False


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_only_get_and_post_exist(svc, method):
    r = getattr(jwt_client(svc["admin"].user), method)(url(svc["c1"], svc["user"]), {}, format="json")
    assert r.status_code == 405 and r["Cache-Control"] == "no-store"
    assert CompanyMembership.objects.get(pk=svc["user"].pk).status == "active"


def test_the_preview_writes_nothing(svc):
    tables = (AccessChangeLog, TeamChangeLog, MembershipPermission, Invitation, TeamMembership)
    before = [m.objects.count() for m in tables]
    with CaptureQueriesContext(connection) as ctx:
        body(svc, "user")
    sql = [q["sql"].lstrip().upper() for q in ctx.captured_queries]
    assert not [q for q in sql if q.startswith(("INSERT", "UPDATE", "DELETE"))]
    assert [m.objects.count() for m in tables] == before


# --- blockers ------------------------------------------------------------------------------------


def test_previewing_yourself_shows_the_self_blocker(svc):
    assert body(svc, "admin")["blockers"] == ["cannot_edit_self"]


@pytest.mark.parametrize("target", ["user", "ro", "manager", "admin2"])
def test_others_have_no_blockers_and_last_admin_is_never_shown(svc, target):
    """
    An authorised caller is an active Admin other than the target, so the target is never the
    last Admin. That rule is the service's, under the lock (a later phase tests it there).
    """
    assert body(svc, target)["blockers"] == []


# --- holdings ------------------------------------------------------------------------------------


def test_a_member_holding_nothing(svc):
    data = body(svc, "ro")
    held = data["holdings"]
    assert held["teams"] == held["job_roles"] == held["overrides"] == held["sent_invitations"] == []
    assert held["deals"] is None and held["phone_lines"] is None and held["report_credit"] is None
    assert data["not_yet_supported"] == ["deals", "phone_lines", "report_credit"]
    assert data["handover_options"] == {"sent_invitations": ["revoke", "take_over"]}


def test_teams_say_whether_removal_would_leave_them_empty(svc):
    alone = create_team(SYSTEM, svc["c1"], "Bravo", [svc["user"]])
    shared = create_team(SYSTEM, svc["c1"], "Alpha", [svc["user"], svc["ro"]])
    create_team(SYSTEM, svc["c1"], "Charlie", [svc["ro"]])  # not theirs
    assert body(svc, "user")["holdings"]["teams"] == [
        {"id": str(shared.pk), "name": "Alpha", "would_be_left_empty": False},
        {"id": str(alone.pk), "name": "Bravo", "would_be_left_empty": True},
    ]


def test_job_roles_include_inactive_ones(svc):
    sales, va = role(svc, "sales"), role(svc, "va")
    assign_job_role(svc["user"], sales)
    assign_job_role(svc["user"], va)
    JobRole.objects.filter(pk=va.pk).update(is_active=False)
    assert body(svc, "user")["holdings"]["job_roles"] == [
        {"id": str(sales.pk), "name": "Sales", "slug": "sales", "is_active": True},
        {"id": str(va.pk), "name": "Va", "slug": "va", "is_active": False},
    ]


def test_overrides_are_listed_with_their_retired_flag(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "all"))
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("ai.bot", "deny"))
    Permission.objects.filter(code="ai.bot").update(is_active=False)
    assert body(svc, "user")["holdings"]["overrides"] == [
        {"code": "ai.bot", "effect": "deny", "value": "", "retired": True},
        {"code": "leads.scope", "effect": "grant", "value": "all", "retired": False},
    ]


def test_only_their_pending_unexpired_invitations_are_listed(svc):
    first = invite(svc, "admin2", "first@example.com")
    second = invite(svc, "admin2", "second@example.com", access_level="read_only")
    revoked = invite(svc, "admin2", "revoked@example.com")
    revoke_invitation(Actor.api(svc["admin"]), svc["c1"].pk, revoked.pk)
    stale = invite(svc, "admin2", "stale@example.com")
    Invitation.objects.filter(pk=stale.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    invite(svc, "admin", "not-theirs@example.com")
    listed = body(svc, "admin2")["holdings"]["sent_invitations"]
    assert [i["id"] for i in listed] == [str(first.pk), str(second.pk)]
    assert all(set(i) == INVITATION_KEYS for i in listed)
    assert listed[1]["access_level"] == "read_only"


def test_another_companys_invitations_never_appear(svc):
    other_admin = svc["member"](svc["c2"], "admin-b@example.com", "admin")
    create_invitation(Actor.api(other_admin), svc["c2"].pk, "elsewhere@example.com")
    assert body(svc, "admin2")["holdings"]["sent_invitations"] == []


# --- the removal version -------------------------------------------------------------------------


def test_the_version_is_a_stable_sha256(svc):
    first, second = version(svc, "user"), version(svc, "user")
    assert HEX64.match(first) and first == second


def test_members_with_the_same_holdings_have_different_versions(svc):
    assert version(svc, "user") != version(svc, "manager")


def test_the_version_is_the_service_value(svc):
    target = removal.removable_member(svc["c1"].pk, svc["user"].pk)
    assert version(svc, "user") == removal.removal_version(target, removal.holdings(target))


def test_the_version_does_not_depend_on_row_order(svc):
    """Listing order is a display matter; the version sorts everything itself."""
    target = removal.removable_member(svc["c1"].pk, svc["user"].pk)
    a, b = role(svc, "sales"), role(svc, "va")
    assign_job_role(svc["user"], a)
    assign_job_role(svc["user"], b)
    held = removal.holdings(target)
    flipped = {**held, "job_roles": list(reversed(held["job_roles"]))}
    assert removal.removal_version(target, held) == removal.removal_version(target, flipped)


def _changes(s, target, change):
    before = version(s, target)
    change()
    after = version(s, target)
    assert before != after, "the version must change"
    return after


def _unchanged(s, target, change):
    before = version(s, target)
    change()
    assert version(s, target) == before, "the version must not change"


def test_the_version_follows_the_access_level(svc):
    _changes(svc, "user", lambda: change_access_level(SYSTEM, svc["user"], "read_only"))


def test_the_version_follows_team_links(svc):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["ro"]])
    _changes(svc, "user", lambda: add_member(SYSTEM, team, svc["user"]))
    _changes(svc, "user", lambda: remove_member(SYSTEM, team, svc["user"]))


def test_the_version_follows_whether_a_team_would_be_left_empty(svc):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["user"], svc["ro"]])
    _changes(svc, "user", lambda: remove_member(SYSTEM, team, svc["ro"]))  # now they are alone
    _changes(svc, "user", lambda: add_member(SYSTEM, team, svc["manager"]))  # no longer alone


def test_the_version_follows_job_roles(svc):
    sales = role(svc, "sales")
    _changes(svc, "user", lambda: assign_job_role(svc["user"], sales))
    _changes(svc, "user", lambda: unassign_job_role(svc["user"], sales))


def test_the_version_follows_overrides(svc):
    member = svc["user"]
    _changes(svc, "user", lambda: set_permission_override(SYSTEM, member, OverrideSpec("leads.scope", "grant", "own")))
    # Only the value changes (own -> all): it still counts.
    _changes(svc, "user", lambda: set_permission_override(SYSTEM, member, OverrideSpec("leads.scope", "grant", "all")))
    _changes(svc, "user", lambda: set_permission_override(SYSTEM, member, OverrideSpec("leads.scope", "deny")))
    _changes(svc, "user", lambda: clear_permission_override(SYSTEM, member, "leads.scope"))


def test_the_version_follows_sent_invitations(svc):
    holder = {}
    _changes(svc, "admin2", lambda: holder.update(i=invite(svc, "admin2", "new@example.com")))
    i = holder["i"]
    _changes(svc, "admin2", lambda: resend_invitation(Actor.api(svc["admin2"]), svc["c1"].pk, i.pk))
    _changes(svc, "admin2", lambda: revoke_invitation(Actor.api(svc["admin"]), svc["c1"].pk, i.pk))


def test_the_version_follows_an_invitation_expiring(svc):
    i = invite(svc, "admin2", "soon@example.com")
    _changes(
        svc, "admin2",
        lambda: Invitation.objects.filter(pk=i.pk).update(expires_at=timezone.now() - timedelta(seconds=1)),
    )


def test_a_resend_by_someone_else_takes_the_invitation_off_this_member(svc):
    i = invite(svc, "admin2", "moved@example.com")
    _changes(svc, "admin2", lambda: resend_invitation(Actor.api(svc["admin"]), svc["c1"].pk, i.pk))
    assert body(svc, "admin2")["holdings"]["sent_invitations"] == []


# --- state deliberately left out of the version (see apps/members/removal.py) --------------------


def test_renaming_a_team_or_a_job_role_does_not_change_the_version(svc):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["user"]])
    sales = role(svc, "sales")
    assign_job_role(svc["user"], sales)
    _unchanged(svc, "user", lambda: rename_team(SYSTEM, team, "Renamed"))
    _unchanged(svc, "user", lambda: JobRole.objects.filter(pk=sales.pk).update(name="Sellers"))


def test_profile_edits_do_not_change_the_version(svc):
    user = User.objects.get(pk=svc["user"].user_id)
    user.first_name = "Renamed"

    _unchanged(svc, "user", lambda: user.save(update_fields=["first_name"]))


def test_disabling_the_account_does_not_change_the_version(svc):
    _unchanged(svc, "user", lambda: User.objects.filter(pk=svc["user"].user_id).update(is_active=False))


def test_deactivating_a_held_job_role_does_not_change_the_version(svc):
    sales = role(svc, "sales")
    assign_job_role(svc["user"], sales)
    _unchanged(svc, "user", lambda: JobRole.objects.filter(pk=sales.pk).update(is_active=False))


def test_retiring_an_overridden_permission_does_not_change_the_version(svc):
    set_permission_override(SYSTEM, svc["user"], OverrideSpec("ai.bot", "grant"))
    _unchanged(svc, "user", lambda: Permission.objects.filter(code="ai.bot").update(is_active=False))


def test_sending_the_emailed_link_again_does_not_change_the_version(svc):
    i = invite(svc, "admin2", "link@example.com")
    later = timezone.now() + timedelta(minutes=1)
    _unchanged(
        svc, "admin2",
        lambda: Invitation.objects.filter(pk=i.pk).update(
            email_sent_at=later, updated_at=later, email_token_digest="f" * 64,
        ),
    )


def test_other_members_changes_do_not_change_the_version(svc):
    _unchanged(svc, "user", lambda: change_access_level(SYSTEM, svc["ro"], "user"))
    _unchanged(svc, "user", lambda: set_permission_override(SYSTEM, svc["ro"], OverrideSpec("ai.bot", "grant")))


# --- query count ---------------------------------------------------------------------------------


def _measure(s, target):
    client = jwt_client(s["admin"].user)
    with CaptureQueriesContext(connection) as ctx:
        r = client.get(url(s["c1"], s[target]))
    measured = len(ctx.captured_queries)  # read now: a later request resets the query log
    assert r.status_code == 200
    return measured, r.json()


def test_the_query_count_does_not_grow_with_holdings(svc):
    empty, data = _measure(svc, "admin2")
    assert all(data["holdings"][k] == [] for k in ("teams", "job_roles", "overrides", "sent_invitations"))
    for n in range(3):
        create_team(SYSTEM, svc["c1"], f"Team {n}", [svc["admin2"]])
        assign_job_role(svc["admin2"], role(svc, f"role{n}"))
        invite(svc, "admin2", f"guest{n}@example.com", job_roles=[role(svc, f"extra{n}")])
    for code in ("ai.bot", "ai.notes", "ai.settings"):
        MembershipPermission.objects.create(
            membership=svc["admin2"], permission=svc["catalog"][code], effect="deny",
        )
    full, data = _measure(svc, "admin2")
    # The cheaper count must not come from a thinner answer: everything held is there.
    held = data["holdings"]
    assert [len(held[k]) for k in ("teams", "job_roles", "overrides", "sent_invitations")] == [3, 3, 3, 3]
    assert data["version"] == removal.removal_version(
        svc["admin2"], removal.holdings(removal.removable_member(svc["c1"].pk, svc["admin2"].pk))
    )
    # Measured on SQLite: 8 (authentication, tenant, target, teams, job roles, overrides,
    # invitations, hand-off defaults [H5]), plus 1 for the invitations' job roles when there are invitations.
    assert empty <= 8
    assert full == empty + 1


# --- OpenAPI -------------------------------------------------------------------------------------


def test_the_endpoint_is_documented(svc):
    schema = SchemaGenerator().get_schema(request=None, public=True)
    path = "/api/v1/companies/{company_id}/members/{membership_id}/removal/"
    operations = schema["paths"][path]
    assert set(operations) - {"parameters"} == {"get", "post"}
    responses = operations["get"]["responses"]
    assert set(responses) == {"200", "403", "404"}
    assert responses["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/RemovalPreview")
