"""
Pending members: a pending member holds nothing, but what is stored on them takes
effect at activation. Write time compares what they WOULD hold; first activation
replays the change log and checks every increase still in force against its
maker's CURRENT authority (services._assert_pending_access_authorized).

``svc["manager"]`` is a User holding team.manage_access, without leads.delete.
"""

from contextlib import contextmanager

import pytest

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    approve_pending_access as _approve,
    pending_access_version,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts.models import CompanyMembership, User

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
BLOCKED, UNVERIFIABLE = "unauthorized_pending_grant", "unverifiable_pending_access"


def grant(code, value=""):
    return OverrideSpec(code, "grant", value)


def deny(code):
    return OverrideSpec(code, "deny")


@pytest.fixture
def team(svc):
    svc["pending"] = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    return svc


def approve_pending_access(actor, target):
    """Approve exactly the history as it is now (what an Admin who just reviewed it does)."""
    return _approve(actor, target, pending_access_version(target))


def api(team, who):
    return Actor.api(team[who])


def fresh(member):
    return CompanyMembership.objects.get(pk=member.pk)


def holds(member, code, minimum=None):
    return resolver.has_perm(fresh(member), code, minimum)


def activate(team, actor="admin", target="pending"):
    return set_membership_status(api(team, actor), team[target], "active")


def refused(call, error=AccessValidationError):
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
    granted_by = set(
        MembershipPermission.objects.filter(membership=m).values_list("permission__code", "granted_by_id")
    )
    return m.status, m.access_level, m.joined_at, stored(m), granted_by, AccessChangeLog.objects.count()


def give_manager(team, *specs):
    for spec in specs:
        set_permission_override(SYSTEM, team["manager"], spec)


def deactivate_account(member):
    User.objects.filter(pk=member.user_id).update(is_active=False)


@contextmanager
def old_rules(monkeypatch):
    """The write-time checks as they were before Stage 8.1: reproduces the vulnerability."""
    with monkeypatch.context() as m:
        for name in ("_assert_ceiling", "_assert_no_admin_only_grant", "_assert_judgeable"):
            m.setattr(services, name, lambda *args, **kwargs: None)
        yield


# How a manager loses the authority they had when they made a change.
LOSSES = {
    "permission": lambda t, code: set_permission_override(SYSTEM, t["manager"], deny(code)),
    "manage_access": lambda t, code: clear_permission_override(SYSTEM, t["manager"], "team.manage_access"),
    "read_only": lambda t, code: change_access_level(SYSTEM, t["manager"], "read_only"),
    "removed": lambda t, code: set_membership_status(SYSTEM, t["manager"], "removed"),
    "account_off": lambda t, code: deactivate_account(t["manager"]),
}


# --- write time: a pending member is judged by what they would hold ----------


@pytest.mark.parametrize(
    "spec",
    [grant("leads.delete"), grant("leads.scope", "all"), grant("reports.level", "overview"),
     grant("seller_contacts.export")],
    ids=lambda s: f"{s.code}={s.value}",
)
@pytest.mark.parametrize(
    "write",
    [set_permission_override, lambda a, t, s: set_permission_overrides(a, t, [s])],
    ids=["one", "replace"],
)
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
    assert refused(call) == "permission_admin_only"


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


def test_active_members_behave_as_before(team):
    manager = api(team, "manager")
    call = lambda: set_permission_override(manager, team["user"], grant("leads.delete"))
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    give_manager(team, grant("leads.delete"))
    assert set_permission_override(manager, team["user"], grant("leads.delete")).changed
    set_permission_override(SYSTEM, team["manager"], deny("leads.delete"))
    assert holds(team["user"], "leads.delete")  # an active grant is not revoked


# --- write time: retired permissions (active and pending members alike) -------


@pytest.mark.parametrize("target", ["pending", "user"])
def test_clearing_a_deny_on_a_retired_permission_is_still_judged(team, target):
    """The manager's own deny is dormant too; it would return with the permission."""
    give_manager(team, deny("leads.create"))
    set_permission_override(SYSTEM, team[target], deny("leads.create"))
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.create"])
    call = lambda: clear_permission_override(api(team, "manager"), team[target], "leads.create")
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    assert stored(team[target]) == {("leads.create", "deny", "")}
    assert clear_permission_override(api(team, "admin"), team[target], "leads.create").changed


@pytest.mark.parametrize("target", ["pending", "user"])
def test_a_manager_who_holds_it_can_clear_a_retired_deny(team, target):
    set_permission_override(SYSTEM, team[target], deny("leads.create"))
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.create"])
    assert clear_permission_override(api(team, "manager"), team[target], "leads.create").changed


def test_a_deny_on_a_code_the_registry_no_longer_has_is_an_admins_to_clear(team, monkeypatch):
    set_permission_override(SYSTEM, team["pending"], deny("leads.create"))
    real = registry.get_definition

    def get_definition(code):
        if code == "leads.create":
            raise registry.UnknownPermission(code)
        return real(code)

    monkeypatch.setattr(registry, "get_definition", get_definition)
    call = lambda: clear_permission_override(api(team, "manager"), team["pending"], "leads.create")
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"
    assert clear_permission_override(api(team, "admin"), team["pending"], "leads.create").changed


# --- activation: grants -------------------------------------------------------


def manager_grant(team, code="leads.delete", value=""):
    """A grant that is legitimate when made."""
    give_manager(team, grant(code, value))
    set_permission_override(api(team, "manager"), team["pending"], grant(code, value))


def lost(team, loss, code="leads.delete"):
    LOSSES[loss](team, code)


def operator_actor(team, kind):
    operator = User.objects.create_superuser(email=f"{kind}@example.com", password="pw-12345!x")
    return {"system": SYSTEM, "operator": Actor.django_admin(operator)}[kind]


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("actor", ["admin", "system", "operator"])
def test_activation_is_refused_once_the_grantor_loses_authority(team, loss, actor):
    manager_grant(team)
    lost(team, loss)
    who = api(team, "admin") if actor == "admin" else operator_actor(team, actor)
    before = state(team["pending"])
    with pytest.raises(AccessValidationError) as exc:
        set_membership_status(who, team["pending"], "active")
    assert exc.value.code == BLOCKED and "leads.delete" in exc.value.messages[0]
    assert state(team["pending"]) == before


def test_with_the_grantor_in_good_standing_activation_works(team):
    """Membership and account both active, and an unrelated loss of authority."""
    manager_grant(team)
    set_permission_override(SYSTEM, team["manager"], deny("leads.edit"))
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_a_teams_grant_needs_an_admin_even_if_the_manager_holds_it(team, monkeypatch):
    give_manager(team, grant("team.teams"))
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("team.teams"))
    assert refused(lambda: activate(team)) == BLOCKED
    approve_pending_access(api(team, "admin"), team["pending"])
    activate(team)
    assert holds(team["pending"], "team.teams")


@pytest.mark.parametrize(
    "code, value", [("leads.delete", ""), ("leads.scope", "all"), ("reports.level", "detailed")]
)
def test_the_original_vulnerability_no_longer_activates(team, monkeypatch, code, value):
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant(code, value))
    assert refused(lambda: activate(team)) == BLOCKED
    assert fresh(team["pending"]).status == "pending" and not holds(team["pending"], code, value or None)


def test_an_admin_grantor_who_was_demoted_no_longer_vouches(team):
    set_permission_override(api(team, "admin2"), team["pending"], grant("leads.delete"))
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team)) == BLOCKED


@pytest.mark.parametrize("how", ["account", "membership", "demoted"])
def test_an_admin_grantor_must_stay_a_valid_admin(team, how):
    set_permission_override(api(team, "admin2"), team["pending"], grant("leads.delete"))
    if how == "account":
        deactivate_account(team["admin2"])
    elif how == "membership":
        set_membership_status(SYSTEM, team["admin2"], "removed")
    else:
        change_access_level(SYSTEM, team["admin2"], "read_only")
    assert refused(lambda: activate(team)) == BLOCKED


def test_an_admin_grantor_in_good_standing_vouches(team):
    set_permission_override(api(team, "admin2"), team["pending"], grant("leads.delete"))
    assert activate(team).changed


@pytest.mark.parametrize("trusted", ["system", "operator", "operator_with_membership"])
def test_trusted_grants_stand(team, trusted):
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    if trusted == "operator_with_membership":
        CompanyMembership.objects.create(
            company=team["c1"], user=operator, status="active", access_level="user"
        )
    actor = SYSTEM if trusted == "system" else Actor.django_admin(operator)
    set_permission_override(actor, team["pending"], grant("leads.delete"))
    assert activate(team).changed and holds(team["pending"], "leads.delete")


@pytest.mark.parametrize("trusted", ["operator", "operator_with_membership"])
def test_an_operator_whose_account_is_off_no_longer_vouches(team, trusted):
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    if trusted == "operator_with_membership":
        CompanyMembership.objects.create(
            company=team["c1"], user=operator, status="active", access_level="user"
        )
    set_permission_override(Actor.django_admin(operator), team["pending"], grant("leads.delete"))
    User.objects.filter(pk=operator.pk).update(is_active=False)
    assert refused(lambda: activate(team)) == BLOCKED


def test_an_account_that_is_off_cannot_make_changes(team):
    deactivate_account(team["manager"])
    call = lambda: set_permission_override(api(team, "manager"), team["pending"], deny("leads.edit"))
    assert refused(call, AccessDenied) == "actor_inactive"


# --- activation: access-level increases and cleared denies -------------------


def raised_by_manager(team):
    """read_only pending member raised to user by the manager, legitimately."""
    change_access_level(SYSTEM, team["pending"], "read_only")
    change_access_level(api(team, "manager"), team["pending"], "user")


@pytest.mark.parametrize("loss", LOSSES)
def test_a_level_increase_is_rechecked_at_activation(team, loss):
    raised_by_manager(team)
    lost(team, loss, "leads.create")
    before = state(team["pending"])
    exc = refused(lambda: activate(team))
    assert exc == BLOCKED and state(team["pending"]) == before


def test_a_level_increase_by_someone_in_good_standing_activates(team):
    raised_by_manager(team)
    assert activate(team).changed and holds(team["pending"], "leads.create")


@pytest.mark.parametrize("loss", LOSSES)
def test_a_cleared_deny_is_rechecked_at_activation(team, loss):
    set_permission_override(SYSTEM, team["pending"], deny("leads.create"))
    clear_permission_override(api(team, "manager"), team["pending"], "leads.create")
    lost(team, loss, "leads.create")
    assert refused(lambda: activate(team)) == BLOCKED


def test_a_cleared_deny_by_someone_in_good_standing_activates(team):
    set_permission_override(SYSTEM, team["pending"], deny("leads.create"))
    clear_permission_override(api(team, "manager"), team["pending"], "leads.create")
    assert activate(team).changed and holds(team["pending"], "leads.create")


def test_the_vulnerable_level_raise_and_cleared_deny_no_longer_activate(team, monkeypatch):
    give_manager(team, deny("leads.create"))
    set_permission_override(SYSTEM, team["pending"], deny("leads.create"))
    with old_rules(monkeypatch):
        clear_permission_override(api(team, "manager"), team["pending"], "leads.create")
    assert refused(lambda: activate(team)) == BLOCKED


def test_an_untouched_pending_member_activates_without_ceremony(team):
    assert activate(team).changed and not holds(team["pending"], "leads.delete")


def test_a_pending_member_created_read_only_activates(team):
    """Started below the default and unlogged: nothing was raised."""
    CompanyMembership.objects.filter(pk=team["pending"].pk).update(access_level="read_only")
    assert activate(team).changed


# --- activation: several contributors -----------------------------------------


def test_every_contributor_to_one_permission_answers_for_their_step(team):
    give_manager(team, grant("reports.level", "overview"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "overview"))
    set_permission_override(api(team, "admin2"), team["pending"], grant("reports.level", "detailed"))
    # The manager answers for "overview", admin2 for "detailed".
    clear_permission_override(SYSTEM, team["manager"], "reports.level")
    assert refused(lambda: activate(team)) == BLOCKED
    give_manager(team, grant("reports.level", "overview"))
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team)) == BLOCKED
    change_access_level(SYSTEM, team["admin2"], "admin")
    assert activate(team).changed and holds(team["pending"], "reports.level", "detailed")


def test_one_grantor_making_several_changes(team):
    give_manager(team, grant("leads.delete"), grant("reports.level", "overview"))
    manager = api(team, "manager")
    set_permission_override(manager, team["pending"], grant("leads.delete"))
    set_permission_override(manager, team["pending"], grant("reports.level", "overview"))
    clear_permission_override(manager, team["pending"], "leads.delete")
    set_permission_override(manager, team["pending"], grant("leads.delete"))
    set_permission_override(SYSTEM, team["manager"], deny("reports.level"))
    exc = pytest.raises(AccessValidationError, lambda: activate(team)).value
    assert exc.code == BLOCKED and "reports.level" in exc.messages[0] and "leads.delete" not in exc.messages[0]


def test_mixed_grantors_only_the_one_who_lost_authority_blocks(team):
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    set_permission_override(api(team, "admin2"), team["pending"], grant("seller_contacts.export"))
    set_permission_override(SYSTEM, team["manager"], deny("leads.delete"))
    exc = pytest.raises(AccessValidationError, lambda: activate(team)).value
    assert "leads.delete" in exc.messages[0] and "seller_contacts" not in exc.messages[0]


def test_lowering_removes_the_steps_above_it(team):
    """Raised, lowered and raised again: only the last raise still contributes."""
    give_manager(team, grant("reports.level", "detailed"))
    manager = api(team, "manager")
    set_permission_override(manager, team["pending"], grant("reports.level", "detailed"))
    set_permission_override(api(team, "admin2"), team["pending"], deny("reports.level"))
    clear_permission_override(SYSTEM, team["manager"], "reports.level")  # manager loses it all
    assert activate(team).changed  # the manager's raise was lowered away


# --- lowering keeps the original grantor --------------------------------------


def granted_by(team, code):
    return MembershipPermission.objects.get(
        membership=team["pending"], permission__code=code
    ).granted_by_id


def test_a_manager_lowering_an_admins_choice_grant_does_not_become_the_grantor(team):
    set_permission_override(api(team, "admin"), team["pending"], grant("reports.level", "detailed"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "overview"))
    assert granted_by(team, "reports.level") == team["admin"].pk
    entry = AccessChangeLog.objects.filter(kind="grant", actor=team["manager"]).get()
    assert (entry.old_value, entry.new_value) == ("grant:detailed", "grant:overview")
    assert activate(team).changed and holds(team["pending"], "reports.level", "overview")


def test_a_manager_lowering_a_boolean_grant_leaves_nothing_to_answer_for(team):
    set_permission_override(api(team, "admin"), team["pending"], grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], deny("leads.delete"))
    assert MembershipPermission.objects.get(membership=team["pending"]).effect == "deny"
    assert activate(team).changed and not holds(team["pending"], "leads.delete")


def test_raising_does_take_over_the_grantor(team):
    give_manager(team, grant("reports.level", "detailed"))
    set_permission_override(api(team, "admin"), team["pending"], grant("reports.level", "overview"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "detailed"))
    assert granted_by(team, "reports.level") == team["manager"].pk


def test_the_original_grantor_still_answers_after_a_reduction(team):
    set_permission_override(api(team, "admin2"), team["pending"], grant("reports.level", "detailed"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "overview"))
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team)) == BLOCKED


# --- Admin-level pending members ----------------------------------------------


def test_a_stored_grant_cannot_hide_behind_an_admin_level(team, monkeypatch):
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    change_access_level(api(team, "admin"), team["pending"], "admin")
    assert refused(lambda: activate(team)) == BLOCKED  # not waved through as an Admin
    assert fresh(team["pending"]).status == "pending"


def test_admin_level_pending_then_demoted_holds_only_what_was_authorized(team):
    set_permission_override(api(team, "admin"), team["pending"], grant("leads.delete"))
    change_access_level(api(team, "admin"), team["pending"], "admin")
    activate(team)
    change_access_level(api(team, "admin"), team["pending"], "user")
    assert holds(team["pending"], "leads.delete")


def test_a_manager_still_cannot_make_an_admin(team):
    call = lambda: change_access_level(api(team, "manager"), team["pending"], "admin")
    assert refused(call, AccessDenied) == "only_admin_creates_admin"


def test_an_admin_who_made_an_admin_must_still_be_an_admin(team):
    change_access_level(api(team, "admin2"), team["pending"], "admin")
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team)) == BLOCKED


def test_an_unexplained_admin_level_cannot_be_activated(team):
    CompanyMembership.objects.filter(pk=team["pending"].pk).update(access_level="admin")
    assert refused(lambda: activate(team)) == UNVERIFIABLE


# --- retired permissions ------------------------------------------------------


def test_a_retired_grant_that_is_no_longer_authorized_still_blocks(team):
    manager_grant(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"])
    lost(team, "removed")
    assert refused(lambda: activate(team)) == BLOCKED  # it would come back with the permission


def test_a_grant_for_a_code_no_longer_registered_needs_an_admin(team, monkeypatch):
    manager_grant(team)
    real = registry.get_definition

    def get_definition(code):
        if code == "leads.delete":
            raise registry.UnknownPermission(code)
        return real(code)

    monkeypatch.setattr(registry, "get_definition", get_definition)
    assert refused(lambda: activate(team)) == BLOCKED


# --- history that cannot be verified, and approval ----------------------------


def legacy_grant(team, code="leads.delete", **log):
    """What older data looks like: a row and a log entry with no order (or no log)."""
    permission = Permission.objects.get(code=code)
    MembershipPermission.objects.create(
        membership=team["pending"], permission=permission, effect="grant", granted_by=team["manager"]
    )
    if log is not None and not log.get("no_log"):
        AccessChangeLog.objects.create(
            company=team["c1"], target=team["pending"], actor=team["manager"], source="api",
            kind="grant", permission=permission, old_value="", new_value="grant", sequence=None,
        )


@pytest.mark.parametrize("log", [{"no_log": True}, {}], ids=["no_log_entry", "entry_without_order"])
def test_history_that_cannot_be_verified_blocks_activation(team, log):
    legacy_grant(team, **log)
    before = state(team["pending"])
    assert refused(lambda: activate(team)) == UNVERIFIABLE
    assert state(team["pending"]) == before


def test_an_entry_that_does_not_follow_from_the_last_blocks(team):
    manager_grant(team)
    AccessChangeLog.objects.create(
        company=team["c1"], target=team["pending"], actor=team["manager"], source="api",
        kind="grant", permission=Permission.objects.get(code="leads.delete"),
        old_value="deny", new_value="grant", sequence=99,
    )
    assert refused(lambda: activate(team)) == UNVERIFIABLE


def test_approval_resolves_what_cannot_be_verified(team):
    legacy_grant(team)
    entries = approve_pending_access(api(team, "admin"), team["pending"]).log_entries
    assert [e.kind for e in entries] == ["approved", "approved"]
    assert (entries[0].permission_id, entries[0].new_value) == (None, "user")
    assert entries[1].permission.code == "leads.delete" and entries[1].new_value == "grant"
    assert [e.sequence for e in entries] == sorted(e.sequence for e in entries)
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_approval_resolves_a_blocked_activation_without_changing_anything(team):
    manager_grant(team)
    lost(team, "removed")
    assert refused(lambda: activate(team)) == BLOCKED
    before = (fresh(team["pending"]).access_level, stored(team["pending"]))
    approve_pending_access(api(team, "admin"), team["pending"])
    assert (fresh(team["pending"]).access_level, stored(team["pending"])) == before
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_the_approver_must_stay_an_active_admin(team):
    manager_grant(team)
    lost(team, "removed")
    approve_pending_access(api(team, "admin2"), team["pending"])
    deactivate_account(team["admin2"])
    assert refused(lambda: activate(team)) == BLOCKED
    approve_pending_access(api(team, "admin"), team["pending"])
    assert activate(team).changed


def test_changes_after_an_approval_are_judged_on_their_own(team):
    manager_grant(team, "leads.delete")
    approve_pending_access(api(team, "admin"), team["pending"])
    lost(team, "removed")
    assert activate(team).changed  # the approved grant stands; nothing else was done


def test_a_change_after_an_approval_by_someone_who_lost_authority_blocks(team):
    approve_pending_access(api(team, "admin"), team["pending"])
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    lost(team, "removed")
    assert refused(lambda: activate(team)) == BLOCKED


def test_only_a_real_admin_approves_never_ones_own_and_never_active_access(team):
    manager_call = lambda: approve_pending_access(api(team, "manager"), team["pending"])
    assert refused(manager_call, AccessDenied) == "not_authorized"
    own = lambda: approve_pending_access(api(team, "admin"), team["admin"])
    assert refused(own, AccessDenied) == "cannot_edit_self"
    assert refused(lambda: approve_pending_access(api(team, "admin"), team["user"])) == "not_pending"
    assert not AccessChangeLog.objects.filter(kind="approved").exists()


def test_a_removed_never_active_member_can_be_approved_and_reactivated(team, monkeypatch):
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    set_membership_status(SYSTEM, team["pending"], "removed")
    assert refused(lambda: activate(team)) == BLOCKED
    approve_pending_access(api(team, "admin"), team["pending"])
    assert activate(team).changed


def test_reactivating_a_former_member_keeps_their_access(team):
    """Already active once: retention is unchanged, whatever happened to the makers."""
    manager_grant(team)
    activate(team)
    set_membership_status(SYSTEM, team["pending"], "removed")
    set_membership_status(SYSTEM, team["manager"], "removed")
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_change_log_entries_are_numbered_per_member(team):
    manager_grant(team)
    change_access_level(SYSTEM, team["pending"], "read_only")
    set_permission_override(SYSTEM, team["user"], grant("leads.delete"))
    numbers = lambda member: list(
        AccessChangeLog.objects.filter(target=member).order_by("sequence").values_list("sequence", flat=True)
    )
    assert numbers(team["pending"]) == [1, 2] and numbers(team["user"]) == [1]


# --- failed activation, Django admin ------------------------------------------


def test_a_failed_activation_changes_nothing(team):
    manager_grant(team)
    set_permission_override(SYSTEM, team["pending"], grant("support.use"))
    lost(team, "permission")
    before = state(team["pending"])
    assert refused(lambda: activate(team)) == BLOCKED
    assert state(team["pending"]) == before and fresh(team["pending"]).joined_at is None


def admin_form(team, **data):
    return {
        "access_level": "user", "status": "active",
        "job_role_assignments-TOTAL_FORMS": "0", "job_role_assignments-INITIAL_FORMS": "0",
        "job_role_assignments-MIN_NUM_FORMS": "0", "job_role_assignments-MAX_NUM_FORMS": "1000",
        **data,
    }


def operator_client(client):
    client.force_login(User.objects.create_superuser(email="root@example.com", password="pw-12345!x"))
    return client


def change_url(member):
    return f"/admin/accounts/companymembership/{member.pk}/change/"


def test_django_admin_cannot_activate_past_the_check(team, client, monkeypatch):
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    before = state(team["pending"])
    response = operator_client(client).post(change_url(team["pending"]), admin_form(team))
    assert response.status_code == 200 and BLOCKED in response.content.decode()
    assert state(team["pending"]) == before


def test_django_admin_activates_a_member_whose_access_is_in_order(team, client):
    manager_grant(team)
    response = operator_client(client).post(change_url(team["pending"]), admin_form(team))
    assert response.status_code == 302 and fresh(team["pending"]).status == "active"


def test_django_admin_level_change_and_activation_in_one_submission(team, client, monkeypatch):
    """Level first, then status: the check sees the new level."""
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    before = state(team["pending"])
    response = operator_client(client).post(
        change_url(team["pending"]), admin_form(team, access_level="admin")
    )
    assert response.status_code == 200 and BLOCKED in response.content.decode()
    assert state(team["pending"]) == before


def test_django_admin_level_change_by_the_operator_is_trusted(team, client):
    change_access_level(SYSTEM, team["pending"], "read_only")
    response = operator_client(client).post(
        change_url(team["pending"]), admin_form(team, access_level="user", status="active")
    )
    assert response.status_code == 302 and holds(team["pending"], "leads.create")
