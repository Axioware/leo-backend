"""
Stage 8.1 on separate connections: a grant and the activation (or a change to the
grantor) are serialised by the company row, and the second decides from what the
first committed.
"""

import pytest

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.models import MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership

from .concurrency import baseline, check_invariants

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
DELETE = "leads.delete"


@pytest.fixture
def team(svc):
    svc["pending"] = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec(DELETE, "grant"))
    return svc


def grant(team, who):
    return lambda: set_permission_override(
        Actor.api(team[who]), team["pending"].pk, OverrideSpec(DELETE, "grant")
    )


def activate(team):
    return lambda: set_membership_status(Actor.api(team["admin"]), team["pending"].pk, "active")


LOSS = {
    "deny": lambda t: set_permission_override(
        Actor.api(t["admin2"]), t["manager"].pk, OverrideSpec(DELETE, "deny")
    ),
    "level": lambda t: change_access_level(Actor.api(t["admin2"]), t["manager"].pk, "read_only"),
    "status": lambda t: set_membership_status(Actor.api(t["admin2"]), t["manager"].pk, "removed"),
}


def race(harness, first, second):
    """Pause ``first`` before its first audit write, make ``second`` wait for it."""
    holder, gate = harness.start_paused("first", first, services, "_log", when="before")
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.result(), waiter.outcome()


def code(error):
    return None if error is None else error.code


def target_state(team):
    member = CompanyMembership.objects.get(pk=team["pending"].pk)
    granted = MembershipPermission.objects.filter(membership=member).exists()
    return member.status, granted


def holds(team):
    member = CompanyMembership.objects.get(pk=team["pending"].pk)
    return resolver.has_perm(member, DELETE)


@pytest.mark.parametrize("first", ["grant", "activation"])
def test_grant_against_activation(harness, team, first):
    start = baseline()
    calls = {"grant": grant(team, "manager"), "activation": activate(team)}
    second = next(k for k in calls if k != first)
    done, (result, error) = race(harness, calls[first], calls[second])
    assert error is None
    check_invariants(start, [done, result])
    assert target_state(team) == ("active", True) and holds(team)


@pytest.mark.parametrize("loss", LOSS)
def test_grantor_loses_authority_while_activation_waits(harness, team, loss):
    grant(team, "manager")()
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSS[loss](team), activate(team))
    assert code(error) == "unauthorized_pending_grant"
    check_invariants(start, [done])
    assert target_state(team) == ("pending", True)


@pytest.mark.parametrize("loss", LOSS)
def test_activation_that_wins_is_not_undone_by_a_later_loss(harness, team, loss):
    grant(team, "manager")()
    start = baseline()
    done, (result, error) = race(harness, activate(team), lambda: LOSS[loss](team))
    assert error is None
    check_invariants(start, [done, result])
    assert target_state(team) == ("active", True) and holds(team)


@pytest.mark.parametrize(
    "loss, expected",
    [("deny", "exceeds_grant_ceiling"), ("level", "not_authorized"), ("status", "actor_inactive")],
)
def test_a_waiting_grant_uses_the_actors_new_authority(harness, team, loss, expected):
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSS[loss](team), grant(team, "manager"))
    assert code(error) == expected
    check_invariants(start, [done])
    assert target_state(team) == ("pending", False)


def test_admin_and_manager_change_the_same_pending_member(harness, team):
    start = baseline()
    admin_deny = lambda: set_permission_override(
        Actor.api(team["admin"]), team["pending"].pk, OverrideSpec(DELETE, "deny")
    )
    done, (result, error) = race(harness, admin_deny, grant(team, "manager"))
    assert error is None  # the manager holds it, so may replace the deny
    check_invariants(start, [done, result])
    activate(team)()
    assert holds(team)


@pytest.mark.parametrize("order", ["sync_during_activation", "activation_during_sync"])
def test_a_catalog_sync_does_not_let_an_unauthorized_grant_through(harness, team, order):
    """Retiring the permission must not make the stored grant look harmless."""
    MembershipPermission.objects.create(
        membership=team["pending"], permission=team["catalog"]["leads.create"],
        effect="deny",
    )
    MembershipPermission.objects.create(
        membership=team["pending"], permission=team["catalog"]["seller_contacts.export"],
        effect="grant", granted_by=team["manager"],
    )
    retire = lambda: catalog_sync.sync(
        [d for d in registry.all_definitions() if d.code != "seller_contacts.export"]
    )
    if order == "sync_during_activation":
        worker, gate = harness.start_paused(
            "activate", activate(team), services, "_override_rows", when="after"
        )
        harness.start("sync", retire).result()
    else:
        sync, gate = harness.start_paused("sync", retire, catalog_sync, "apply_plan")
        worker = harness.start("activate", activate(team))
        worker.done.wait(10)
    gate.open()
    _, error = worker.outcome()
    assert code(error) == "unauthorized_pending_grant"
    assert target_state(team)[0] == "pending"
