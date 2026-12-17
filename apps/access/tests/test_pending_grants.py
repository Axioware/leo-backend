"""
Stage 8.1: a pending member has no effective permissions, but what is stored on
them takes effect at activation. The grant ceiling therefore compares what they
WOULD hold, and first activation re-checks every grant against its grantor.

``svc["manager"]`` is a User holding team.manage_access, without leads.delete.
"""

import pytest

from apps.access import registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts.models import CompanyMembership, User

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()


def grant(code, value=""):
    return OverrideSpec(code, "grant", value)


def deny(code):
    return OverrideSpec(code, "deny")


@pytest.fixture
def team(svc):
    svc["pending"] = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    return svc


def api(team, who):
    return Actor.api(team[who])


def fresh(member):
    return CompanyMembership.objects.get(pk=member.pk)


def holds(member, code, minimum=None):
    return resolver.has_perm(fresh(member), code, minimum)


def activate(team, actor="admin", target="pending"):
    return set_membership_status(api(team, actor), team[target], "active")


def refused(call, error):
    with pytest.raises(error) as exc:
        call()
    return exc.value.code


def stored(member):
    return set(
        MembershipPermission.objects.filter(membership=member).values_list(
            "permission__code", "effect", "value"
        )
    )


def state(member):
    m = fresh(member)
    return m.status, m.joined_at, stored(m), AccessChangeLog.objects.count()


def give_manager(team, *specs):
    for spec in specs:
        set_permission_override(SYSTEM, team["manager"], spec)


# --- storing on a pending member ---------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [grant("leads.delete"), grant("leads.scope", "all"), grant("reports.level", "overview"),
     grant("seller_contacts.export")],
    ids=lambda s: f"{s.code}={s.value}",
)
@pytest.mark.parametrize("write", [set_permission_override, lambda a, t, s: set_permission_overrides(a, t, [s])],
                         ids=["one", "replace"])
def test_a_manager_cannot_store_a_grant_they_do_not_hold(team, spec, write):
    before = state(team["pending"])
    call = lambda: write(api(team, "manager"), team["pending"], spec)
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    assert state(team["pending"]) == before


def test_choice_grants_are_compared_by_rank(team):
    give_manager(team, grant("reports.level", "overview"))
    manager = api(team, "manager")
    assert set_permission_override(manager, team["pending"], grant("reports.level", "overview")).changed
    call = lambda: set_permission_override(manager, team["pending"], grant("reports.level", "detailed"))
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"


def test_a_manager_can_grant_what_they_hold_and_it_activates(team):
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    assert not holds(team["pending"], "leads.delete")  # still pending
    activate(team)
    assert holds(team["pending"], "leads.delete")


def test_an_admin_can_grant_anything_grantable_to_a_pending_member(team):
    for spec in (grant("leads.delete"), grant("team.teams"), grant("reports.level", "detailed")):
        assert set_permission_override(api(team, "admin"), team["pending"], spec).changed
    activate(team)
    assert holds(team["pending"], "team.teams")


@pytest.mark.parametrize("actor", ["admin", "manager"])
def test_admin_only_stays_admin_only(team, actor):
    call = lambda: set_permission_override(
        api(team, actor), team["pending"], grant("contract_templates.switch")
    )
    assert refused(call, AccessValidationError) == "permission_admin_only"


def test_a_manager_cannot_clear_a_deny_into_a_permission_they_lack(team):
    give_manager(team, deny("leads.create"))
    set_permission_override(SYSTEM, team["pending"], deny("leads.create"))
    call = lambda: clear_permission_override(api(team, "manager"), team["pending"], "leads.create")
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"


def test_clearing_and_lowering_still_work_on_a_pending_member(team):
    set_permission_override(SYSTEM, team["pending"], grant("leads.delete"))
    manager = api(team, "manager")
    assert set_permission_override(manager, team["pending"], deny("leads.edit")).changed
    assert clear_permission_override(manager, team["pending"], "leads.delete").changed
    assert stored(team["pending"]) == {("leads.edit", "deny", "")}


def test_a_level_change_on_a_pending_member_obeys_the_ceiling(team):
    give_manager(team, deny("leads.create"))
    change_access_level(SYSTEM, team["pending"], "read_only")
    call = lambda: change_access_level(api(team, "manager"), team["pending"], "user")
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    assert fresh(team["pending"]).access_level == "read_only"


def test_a_level_change_cannot_wake_a_retained_grant(team):
    set_permission_override(SYSTEM, team["pending"], grant("leads.delete"))
    change_access_level(SYSTEM, team["pending"], "read_only")
    call = lambda: change_access_level(api(team, "manager"), team["pending"], "user")
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"


# --- activation ---------------------------------------------------------------


def manager_grant(team, code="leads.delete"):
    """A grant that is legitimate when made."""
    give_manager(team, grant(code))
    set_permission_override(api(team, "manager"), team["pending"], grant(code))


LOSES_AUTHORITY = {
    "permission": lambda t: set_permission_override(SYSTEM, t["manager"], deny("leads.delete")),
    "manage_access": lambda t: clear_permission_override(SYSTEM, t["manager"], "team.manage_access"),
    "read_only": lambda t: change_access_level(SYSTEM, t["manager"], "read_only"),
    "removed": lambda t: set_membership_status(SYSTEM, t["manager"], "removed"),
}


@pytest.mark.parametrize("loss", LOSES_AUTHORITY)
@pytest.mark.parametrize("actor", ["admin", "system", "operator"])
def test_activation_is_refused_once_the_grantor_loses_authority(team, loss, actor):
    manager_grant(team)
    LOSES_AUTHORITY[loss](team)
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    who = {"admin": api(team, "admin"), "system": SYSTEM, "operator": Actor.django_admin(operator)}[actor]
    before = state(team["pending"])
    with pytest.raises(AccessValidationError) as exc:
        set_membership_status(who, team["pending"], "active")
    assert exc.value.code == "unauthorized_pending_grant" and "leads.delete" in exc.value.messages[0]
    assert state(team["pending"]) == before


def unauthorized_row(team, code="leads.delete", value=""):
    """What the vulnerability left behind: a manager's grant beyond their own."""
    MembershipPermission.objects.create(
        membership=team["pending"], permission=team["catalog"][code], effect="grant",
        value=value, granted_by=team["manager"],
    )


@pytest.mark.parametrize(
    "code, value",
    [("leads.delete", ""), ("leads.scope", "all"), ("team.teams", ""), ("contract_templates.switch", "")],
)
def test_a_stored_unauthorized_grant_blocks_activation(team, code, value):
    unauthorized_row(team, code, value)
    if code == "contract_templates.switch":  # never effective: nothing to protect against
        assert activate(team).changed and not holds(team["pending"], code)
        return
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"


def test_a_teams_grant_needs_an_admin_grantor_even_if_the_manager_holds_it(team):
    give_manager(team, grant("team.teams"))
    unauthorized_row(team, "team.teams")
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"


def test_an_admin_grantor_who_was_demoted_no_longer_vouches(team):
    set_permission_override(api(team, "admin2"), team["pending"], grant("leads.delete"))
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"


def test_an_admin_resolves_by_clearing_then_activates(team):
    unauthorized_row(team)
    set_permission_override(SYSTEM, team["pending"], grant("support.use"))
    clear_permission_override(api(team, "admin"), team["pending"], "leads.delete")
    activate(team)
    assert not holds(team["pending"], "leads.delete")
    assert stored(team["pending"]) == {("support.use", "grant", "")}  # the rest is kept


def test_an_admin_can_vouch_by_clearing_and_granting_again(team):
    unauthorized_row(team)
    admin = api(team, "admin")
    clear_permission_override(admin, team["pending"], "leads.delete")
    set_permission_override(admin, team["pending"], grant("leads.delete"))
    activate(team)
    assert holds(team["pending"], "leads.delete")


def test_pending_removed_reactivated_cannot_skip_the_check(team):
    unauthorized_row(team)
    set_membership_status(SYSTEM, team["pending"], "removed")
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"
    assert fresh(team["pending"]).status == "removed"


def test_reactivating_a_former_member_keeps_their_grants(team):
    """Already active once: retention is unchanged, whatever happened to the grantor."""
    manager_grant(team)
    activate(team)
    set_membership_status(SYSTEM, team["pending"], "removed")
    set_membership_status(SYSTEM, team["manager"], "removed")
    activate(team)
    assert holds(team["pending"], "leads.delete")


@pytest.mark.parametrize("source", ["system", "operator", "operator_with_membership"])
def test_trusted_grants_stay_valid(team, source):
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    if source == "operator_with_membership":
        CompanyMembership.objects.create(
            company=team["c1"], user=operator, status="active", access_level="user"
        )
    actor = SYSTEM if source == "system" else Actor.django_admin(operator)
    set_permission_override(actor, team["pending"], grant("leads.delete"))
    activate(team)
    assert holds(team["pending"], "leads.delete")


def test_grants_that_add_nothing_do_not_block(team):
    """leads.create is a User's baseline; a Read Only member's export is clamped."""
    give_manager(team, deny("leads.create"))
    unauthorized_row(team, "leads.create")
    unauthorized_row(team, "seller_contacts.export")
    change_access_level(SYSTEM, team["pending"], "read_only")
    assert activate(team).changed
    assert not holds(team["pending"], "seller_contacts.export")


def test_a_retired_unauthorized_grant_still_blocks(team):
    """It would come back with the permission."""
    unauthorized_row(team)
    team["catalog"]["leads.delete"].__class__.objects.filter(code="leads.delete").update(is_active=False)
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"


def test_a_grant_for_a_code_no_longer_registered_needs_an_admin(team, monkeypatch):
    unauthorized_row(team)
    real = registry.get_definition

    def get_definition(code):
        if code == "leads.delete":
            raise registry.UnknownPermission(code)
        return real(code)

    monkeypatch.setattr(registry, "get_definition", get_definition)
    assert refused(lambda: activate(team), AccessValidationError) == "unauthorized_pending_grant"


# --- Django admin -------------------------------------------------------------


def test_django_admin_cannot_activate_past_the_check(team, client):
    unauthorized_row(team)
    client.force_login(User.objects.create_superuser(email="root@example.com", password="pw-12345!x"))
    before = state(team["pending"])
    url = f"/admin/accounts/companymembership/{team['pending'].pk}/change/"
    data = {
        "access_level": "user", "status": "active",
        "job_role_assignments-TOTAL_FORMS": "0", "job_role_assignments-INITIAL_FORMS": "0",
        "job_role_assignments-MIN_NUM_FORMS": "0", "job_role_assignments-MAX_NUM_FORMS": "1000",
    }
    response = client.post(url, data)
    assert response.status_code == 200 and "unauthorized_pending_grant" in response.content.decode()
    assert state(team["pending"]) == before


# --- active members are unchanged --------------------------------------------


def test_active_members_behave_as_before(team):
    manager = api(team, "manager")
    call = lambda: set_permission_override(manager, team["user"], grant("leads.delete"))
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    give_manager(team, grant("leads.delete"))
    assert set_permission_override(manager, team["user"], grant("leads.delete")).changed
    set_permission_override(SYSTEM, team["manager"], deny("leads.delete"))
    assert holds(team["user"], "leads.delete")  # an active grant is not revoked
