"""
Stage 11.0, F2: LEO lets only an Admin grant any Team page. team.invites,
team.lead_distribution and team.default_seats now carry ``admin_grant_only`` like
team.teams: a non-Admin manager cannot grant them even while holding them; denying
and clearing stay allowed; operator and system actors are the trusted exception; job
roles change nothing. The Stage 8.1 activation replay applies the same rule.

Stage 11.4 (Decision 4) gives team.manage_availability the same flag, so every test below runs for
it too. The flag restricts who may GRANT it; a User who holds it still holds it.

``svc["manager"]`` is a User holding team.manage_access.
"""

from contextlib import contextmanager

import pytest

from apps.access import registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    approve_pending_access,
    clear_permission_override,
    pending_access_version,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
TEAM_TABS = ("team.invites", "team.lead_distribution", "team.default_seats")
ALL_TEAM_TABS = ("team.teams", *TEAM_TABS)
AVAILABILITY = "team.manage_availability"  # Stage 11.4 Decision 4
ALL_ADMIN_GRANT_ONLY = (*ALL_TEAM_TABS, AVAILABILITY)
codes = pytest.mark.parametrize("code", (*TEAM_TABS, AVAILABILITY))


def grant(code):
    return OverrideSpec(code, "grant")


def deny(code):
    return OverrideSpec(code, "deny")


def api(svc, who):
    return Actor.api(svc[who])


def fresh(member):
    return CompanyMembership.objects.get(pk=member.pk)


def holds(member, code):
    return resolver.has_perm(fresh(member), code)


def stored(member):
    return set(MembershipPermission.objects.filter(membership=member).values_list("permission__code", "effect"))


def refused(call, error):
    with pytest.raises(error) as exc:
        call()
    return exc.value.code


@pytest.fixture
def holding(svc):
    """The manager holds every admin-grant-only code (granted by the system), so no ceiling is in the way."""
    for code in ALL_ADMIN_GRANT_ONLY:
        set_permission_override(SYSTEM, svc["manager"], grant(code))
    return svc


# --- the registry --------------------------------------------------------------------------------


def test_the_four_team_tabs_and_manage_availability_are_admin_grant_only_and_nothing_else_is():
    flagged = {d.code for d in registry.all_definitions() if d.admin_grant_only}
    assert flagged == set(ALL_ADMIN_GRANT_ONLY)


def test_manage_availability_is_admin_grant_only_not_admin_only():
    """Decision 4 restricts granting only: a User may still hold it, Read Only may not."""
    d = registry.get_definition(AVAILABILITY)
    assert d.admin_grant_only and not d.admin_only and not d.read_only_safe
    assert (d.admin, d.user, d.read_only) == (True, False, False)


def test_a_user_granted_manage_availability_by_an_admin_holds_and_keeps_it(svc):
    set_permission_override(Actor.api(svc["admin"]), svc["manager"], grant(AVAILABILITY))
    assert holds(svc["manager"], AVAILABILITY)
    # Unrelated changes by others leave it in force.
    set_permission_override(Actor.api(svc["admin"]), svc["manager"], grant("leads.delete"))
    assert holds(svc["manager"], AVAILABILITY)


@codes
def test_defaults_are_unchanged_admin_only_by_default(code):
    d = registry.get_definition(code)
    assert (d.admin, d.user, d.read_only) == (True, False, False)
    assert not d.admin_only and not d.read_only_safe  # an Admin can still grant it to a User


@codes
def test_with_no_overrides_each_level_resolves_as_before(svc, code):
    assert holds(svc["admin"], code) and not holds(svc["user"], code) and not holds(svc["ro"], code)


# --- who may grant -------------------------------------------------------------------------------


@codes
def test_an_admin_grants_it_and_the_user_then_holds_it(svc, code):
    result = set_permission_override(api(svc, "admin"), svc["user"], grant(code))
    assert result.changed and holds(svc["user"], code)
    assert AccessChangeLog.objects.filter(target=svc["user"], permission__code=code).count() == 1


@codes
def test_a_manager_holding_it_still_cannot_grant_it(holding, code):
    before = (stored(holding["user"]), AccessChangeLog.objects.count())
    call = lambda: set_permission_override(api(holding, "manager"), holding["user"], grant(code))
    assert refused(call, AccessDenied) == "only_admin_grants"
    assert (stored(holding["user"]), AccessChangeLog.objects.count()) == before
    assert not holds(holding["user"], code)


@codes
def test_the_refusal_also_applies_inside_a_batch_with_allowed_changes(holding, code):
    call = lambda: services.set_permission_overrides(
        api(holding, "manager"), holding["user"], [grant(code), deny("leads.edit")]
    )
    assert refused(call, AccessDenied) == "only_admin_grants"
    assert stored(holding["user"]) == set()  # all or nothing


@codes
def test_a_manager_may_deny_and_clear_it(holding, code):
    set_permission_override(api(holding, "admin"), holding["user"], grant(code))
    assert clear_permission_override(api(holding, "manager"), holding["user"], code).changed
    assert set_permission_override(api(holding, "manager"), holding["user"], deny(code)).changed
    assert not holds(holding["user"], code)


@codes
def test_a_read_only_member_cannot_grant_it(svc, code):
    call = lambda: set_permission_override(api(svc, "ro"), svc["user"], grant(code))
    assert refused(call, AccessDenied) == "not_authorized"


@codes
def test_a_plain_user_cannot_grant_it(svc, code):
    set_permission_override(SYSTEM, svc["user"], grant(code))  # holds it, but no team.manage_access
    other = svc["member"](svc["c1"], "other-user@example.com", "user")
    call = lambda: set_permission_override(api(svc, "user"), other, grant(code))
    assert refused(call, AccessDenied) == "not_authorized"


@codes
def test_a_read_only_target_cannot_receive_it_even_from_an_admin(svc, code):
    call = lambda: set_permission_override(api(svc, "admin"), svc["ro"], grant(code))
    assert refused(call, AccessValidationError) == "read_only_clamp"


@codes
def test_job_roles_do_not_bypass_it(holding, code):
    role = JobRole.objects.create(company=holding["c1"], name="Manager", slug="manager")
    assign_job_role(holding["manager"], role)
    assign_job_role(holding["user"], role)
    call = lambda: set_permission_override(api(holding, "manager"), holding["user"], grant(code))
    assert refused(call, AccessDenied) == "only_admin_grants"
    # A User with the Manager job role but no team.manage_access manages nobody.
    other = holding["member"](holding["c1"], "target@example.com", "user")
    call = lambda: set_permission_override(api(holding, "user"), other, grant(code))
    assert refused(call, AccessDenied) == "not_authorized"


@codes
def test_the_system_actor_is_trusted(svc, code):
    assert set_permission_override(SYSTEM, svc["user"], grant(code)).changed


@codes
def test_a_platform_operator_is_trusted(svc, code):
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    assert set_permission_override(Actor.django_admin(operator), svc["user"], grant(code)).changed
    assert holds(svc["user"], code)


# --- first activation (Stage 8.1) ----------------------------------------------------------------


@contextmanager
def old_rules(monkeypatch):
    """Skip the write-time checks, to store a grant the way history from before the flag could."""
    with monkeypatch.context() as m:
        for name in ("_assert_ceiling", "_assert_no_admin_only_grant", "_assert_judgeable"):
            m.setattr(services, name, lambda *args, **kwargs: None)
        yield


@codes
def test_a_managers_grant_on_a_pending_member_needs_an_admin_at_activation(holding, monkeypatch, code):
    pending = holding["member"](holding["c1"], "pending@example.com", "user", status="pending")
    with old_rules(monkeypatch):
        set_permission_override(api(holding, "manager"), pending, grant(code))
    activate = lambda: set_membership_status(api(holding, "admin"), pending, "active")
    assert refused(activate, AccessValidationError) == "unauthorized_pending_grant"
    assert fresh(pending).status == "pending"
    approve_pending_access(api(holding, "admin"), pending, pending_access_version(pending))
    assert activate().changed and holds(pending, code)


@codes
def test_an_admins_grant_on_a_pending_member_activates_normally(svc, code):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    set_permission_override(api(svc, "admin"), pending, grant(code))
    assert set_membership_status(api(svc, "admin"), pending, "active").changed
    assert holds(pending, code)


@codes
def test_a_grant_already_stored_on_an_active_member_stays_in_force(holding, monkeypatch, code):
    """The flag checks new grants only: nothing stored is revoked."""
    with old_rules(monkeypatch):
        set_permission_override(api(holding, "manager"), holding["user"], grant(code))
    assert holds(holding["user"], code)
