"""
Pending members on separate connections. Every test makes the operations
genuinely overlap and says how:

  * ``race``: the first call is stopped while holding the company row lock (before
    its first audit write) and the test waits until PostgreSQL reports the second
    call blocked BY it (pg_blocking_pids), so the order is forced, not hoped for.
  * ``hold_before`` / ``hold_after``: an activation is stopped just before or after
    it reads its contributors, while the test commits the other change on its own
    connection.
Nothing waits on a timer to create an overlap.
"""

import pytest
from django.db import transaction

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    approve_pending_access,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, User

from .concurrency import baseline, check_invariants

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
BLOCKED, UNVERIFIABLE = "unauthorized_pending_grant", "unverifiable_pending_access"
DELETE, CREATE = "leads.delete", "leads.create"


@pytest.fixture
def team(svc):
    svc["pending"] = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec(DELETE, "grant"))
    return svc


def manager(team):
    return Actor.api(team["manager"])


def activate(team):
    return lambda: set_membership_status(Actor.api(team["admin"]), team["pending"].pk, "active")


# What the manager does to the pending member, and what taking their authority away means.
def prepare(team, kind):
    pending = team["pending"].pk
    if kind == "grant":
        return lambda: set_permission_override(manager(team), pending, OverrideSpec(DELETE, "grant")), DELETE
    if kind == "level":
        change_access_level(SYSTEM, pending, "read_only")
        return lambda: change_access_level(manager(team), pending, "user"), CREATE
    set_permission_override(SYSTEM, pending, OverrideSpec(CREATE, "deny"))
    return lambda: clear_permission_override(manager(team), pending, CREATE), CREATE


KINDS = ["grant", "level", "cleared_deny"]

LOSSES = {
    "deny": lambda t, code: set_permission_override(
        Actor.api(t["admin2"]), t["manager"].pk, OverrideSpec(code, "deny")
    ),
    "level": lambda t, code: change_access_level(Actor.api(t["admin2"]), t["manager"].pk, "read_only"),
    "status": lambda t, code: set_membership_status(Actor.api(t["admin2"]), t["manager"].pk, "removed"),
    "manage_access": lambda t, code: clear_permission_override(
        Actor.api(t["admin2"]), t["manager"].pk, "team.manage_access"
    ),
}


def race(harness, first, second):
    """Stop ``first`` holding the company lock; ``second`` must block on it; then finish both."""
    holder, gate = harness.start_paused("first", first, services, "_log", when="before")
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.result(), waiter.outcome()


def hold(harness, call, function, when):
    """Run ``call`` until it reaches ``services.function``; return (worker, gate)."""
    return harness.start_paused("activation", call, services, function, when=when)


def code(error):
    return None if error is None else error.code


def status(team):
    return CompanyMembership.objects.get(pk=team["pending"].pk).status


def holds(team, permission):
    return resolver.has_perm(CompanyMembership.objects.get(pk=team["pending"].pk), permission)


def switch_off(member):
    User.objects.filter(pk=member.user_id).update(is_active=False)


# --- a change against activation, both orders ----------------------------------


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("first", ["change", "activation"])
def test_a_change_against_activation(harness, team, kind, first):
    change, permission = prepare(team, kind)
    start = baseline()
    calls = {"change": change, "activation": activate(team)}
    second = "activation" if first == "change" else "change"
    done, (result, error) = race(harness, calls[first], calls[second])
    assert error is None
    check_invariants(start, [done, result])
    assert status(team) == "active" and holds(team, permission)


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("kind", KINDS)
def test_the_makers_authority_changes_while_activation_waits(harness, team, kind, loss):
    change, permission = prepare(team, kind)
    change()
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSSES[loss](team, permission), activate(team))
    assert code(error) == BLOCKED  # decided from what the first change committed
    check_invariants(start, [done])
    assert status(team) == "pending"


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("kind", KINDS)
def test_an_activation_that_wins_is_not_undone_by_a_later_loss(harness, team, kind, loss):
    change, permission = prepare(team, kind)
    change()
    start = baseline()
    done, (result, error) = race(harness, activate(team), lambda: LOSSES[loss](team, permission))
    assert error is None
    check_invariants(start, [done, result])
    assert status(team) == "active" and holds(team, permission)


@pytest.mark.parametrize(
    "loss, expected",
    [("deny", "exceeds_grant_ceiling"), ("level", "not_authorized"), ("status", "actor_inactive"),
     ("manage_access", "not_authorized")],
)
def test_a_waiting_change_uses_the_actors_new_authority(harness, team, loss, expected):
    change, permission = prepare(team, "grant")
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSSES[loss](team, permission), change)
    assert code(error) == expected
    check_invariants(start, [done])
    assert not MembershipPermission.objects.filter(membership=team["pending"]).exists()


def test_admin_and_manager_change_the_same_pending_member(harness, team):
    start = baseline()
    admin_deny = lambda: set_permission_override(
        Actor.api(team["admin"]), team["pending"].pk, OverrideSpec(DELETE, "deny")
    )
    manager_grant = lambda: set_permission_override(
        manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")
    )
    done, (result, error) = race(harness, admin_deny, manager_grant)
    assert error is None  # the manager holds it, so may replace the deny
    check_invariants(start, [done, result])
    assert activate(team)().changed and holds(team, DELETE)


# --- approval -------------------------------------------------------------------


def test_an_approval_and_a_manager_change_are_serialised(harness, team):
    start = baseline()
    approve = lambda: approve_pending_access(Actor.api(team["admin"]), team["pending"].pk)
    grant = lambda: set_permission_override(
        manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")
    )
    done, (result, error) = race(harness, approve, grant)
    assert error is None
    check_invariants(start, [done, result])
    kinds = list(
        AccessChangeLog.objects.filter(target=team["pending"]).order_by("sequence").values_list("kind", flat=True)
    )
    assert kinds == ["approved", "grant"]  # the approval saw the state before the grant
    assert activate(team)().changed


# --- the account of a maker is switched off --------------------------------------


def granted_by_manager(team):
    set_permission_override(manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant"))


def test_an_account_switched_off_before_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "before")
    harness.start("off", lambda: switch_off(team["manager"])).result()  # commits meanwhile
    assert not activation.done.is_set()
    gate.open()
    assert code(activation.outcome()[1]) == BLOCKED
    assert status(team) == "pending"


def test_an_account_switched_off_after_the_contributors_are_read(harness, team):
    """Equivalent to activating first: the account is switched off afterwards."""
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "after")
    harness.start("off", lambda: switch_off(team["manager"])).result()
    assert not activation.done.is_set()
    gate.open()
    assert activation.outcome()[1] is None
    assert status(team) == "active" and holds(team, DELETE)


def test_an_uncommitted_switch_off_does_not_block_or_count(harness, team):
    granted_by_manager(team)
    gate = harness.gate()

    def switch_off_and_wait():
        with transaction.atomic():
            switch_off(team["manager"])
            gate.pause()  # still uncommitted

    off = harness.start("off", switch_off_and_wait)
    harness.wait_reached(gate, off)
    assert activate(team)() is not None  # the same snapshot rule as any reader: not blocked
    assert status(team) == "active"
    gate.open()
    off.result()


# --- the permission catalog --------------------------------------------------------


def retire(code_):
    return lambda: catalog_sync.sync([d for d in registry.all_definitions() if d.code != code_])


def test_a_sync_committing_before_the_contributors_are_read(harness, team):
    """The maker held leads.delete through a grant that the sync retires."""
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "before")
    harness.start("sync", retire(DELETE)).result()
    assert not activation.done.is_set()
    gate.open()
    assert code(activation.outcome()[1]) == BLOCKED


def test_a_sync_committing_after_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "after")
    harness.start("sync", retire(DELETE)).result()
    assert not activation.done.is_set()
    gate.open()
    assert activation.outcome()[1] is None  # one snapshot: it saw the catalog before the sync
    assert status(team) == "active"


def test_a_sync_still_running_does_not_block_or_change_the_verdict(harness, team):
    granted_by_manager(team)
    sync, gate = harness.start_paused("sync", retire(DELETE), catalog_sync, "apply_plan")
    assert activate(team)().changed  # sees the catalog before the uncommitted sync
    assert not sync.done.is_set()
    gate.open()
    sync.result()
    assert status(team) == "active"


def test_the_write_time_verdict_does_not_depend_on_the_catalog(harness, team):
    """Retired overrides count as in force, so a sync cannot flip a grant-limit decision."""
    set_permission_override(SYSTEM, team["pending"].pk, OverrideSpec(CREATE, "deny"))
    set_permission_override(SYSTEM, team["manager"].pk, OverrideSpec(CREATE, "deny"))
    clear = lambda: clear_permission_override(manager(team), team["pending"].pk, CREATE)
    worker, gate = harness.start_paused("writer", clear, services, "_lock_permissions", when="before")
    harness.start("sync", retire(CREATE)).result()
    assert not worker.done.is_set()
    gate.open()
    assert code(worker.outcome()[1]) == "exceeds_grant_ceiling"
