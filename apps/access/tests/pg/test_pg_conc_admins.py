"""Stage 7.3: concurrent access-level and status changes (company row lock)."""

import pytest

from apps.access import services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.services import change_access_level, set_membership_status
from apps.accounts.models import CompanyMembership

from .concurrency import baseline, check_invariants

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def level(actor, target, value):
    return lambda: change_access_level(actor, target, value)


def status(actor, target, value):
    return lambda: set_membership_status(actor, target, value)


def race(harness, first, second):
    """``first`` is paused with its change uncommitted; ``second`` must wait."""
    a, gate = harness.start_paused("a", first, services, "_log")
    b = harness.start("b", second)
    harness.wait_blocked(b, by=a)
    gate.open()
    return a, b


def current(membership):
    return CompanyMembership.objects.get(pk=membership.pk)


def admins(company):
    return CompanyMembership.objects.filter(
        company=company, status="active", access_level="admin"
    ).count()


def test_two_admins_demoting_each_other(harness, svc):
    admin, admin2 = svc["admin"], svc["admin2"]
    start = baseline()
    a, b = race(
        harness,
        level(Actor.api(admin), admin2, "user"),
        level(Actor.api(admin2), admin, "user"),
    )
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessDenied) and error.code == "not_authorized"
    assert admins(svc["c1"]) == 1
    check_invariants(start, [first])


@pytest.mark.parametrize("kind", ["two_demotions", "two_removals", "demotion_and_removal"])
def test_the_last_admin_survives(harness, svc, kind):
    admin, admin2 = svc["admin"], svc["admin2"]
    system = Actor.system()
    calls = {
        "two_demotions": (level(system, admin2, "user"), level(system, admin, "user")),
        "two_removals": (status(system, admin2, "removed"), status(system, admin, "removed")),
        "demotion_and_removal": (level(system, admin2, "user"), status(system, admin, "removed")),
    }[kind]
    start = baseline()
    a, b = race(harness, *calls)
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessValidationError) and error.code == "last_admin"
    assert admins(svc["c1"]) == 1
    check_invariants(start, [first])


def test_operator_and_api_admin_race(harness, svc, operator):
    admin, admin2 = svc["admin"], svc["admin2"]
    start = baseline()
    a, b = race(
        harness,
        level(Actor.django_admin(operator), admin2, "user"),
        level(Actor.api(admin2), admin, "user"),
    )
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessDenied) and error.code == "not_authorized"
    assert first.log_entries[0].operator_id == operator.pk
    check_invariants(start, [first])


@pytest.mark.parametrize("second_level, changes", [("admin", True), ("read_only", False)])
def test_two_level_changes_on_one_target(harness, svc, second_level, changes):
    target = svc["user"]
    system = Actor.system()
    start = baseline()
    a, b = race(harness, level(system, target, "read_only"), level(system, target, second_level))
    first, second = a.result(), b.result()
    # The waiter re-reads the committed value; asking for it again is a no-op.
    assert second.changed is changes
    assert [e.old_value for e in second.log_entries] == (["read_only"] if changes else [])
    assert current(target).access_level == second_level
    check_invariants(start, [first, second])


def test_removal_beats_a_waiting_level_change(harness, svc):
    target = svc["user"]
    system = Actor.system()
    start = baseline()
    a, b = race(harness, status(system, target, "removed"), level(system, target, "read_only"))
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessValidationError) and error.code == "target_removed"
    check_invariants(start, [first])


def test_actor_removed_while_waiting(harness, svc):
    start = baseline()
    a, b = race(
        harness,
        status(Actor.system(), svc["admin2"], "removed"),
        level(Actor.api(svc["admin2"]), svc["user"], "read_only"),
    )
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessDenied) and error.code == "actor_inactive"
    check_invariants(start, [first])


def test_the_waiter_waits_on_the_company_row(harness, svc):
    # Different targets: only the company row can make the second one wait.
    start = baseline()
    system = Actor.system()
    a, gate = harness.start_paused("a", level(system, svc["user"], "read_only"), services, "_log")
    b = harness.start("b", level(system, svc["ro"], "user"))
    harness.wait_blocked(b, by=a)
    query = harness.waiting_query(b)
    assert '"accounts_company"' in query and "FOR NO KEY UPDATE" in query
    gate.open()
    check_invariants(start, [a.result(), b.result()])


def test_different_companies_do_not_block(harness, svc):
    start = baseline()
    system = Actor.system()
    a, gate = harness.start_paused("a", level(system, svc["user"], "read_only"), services, "_log")
    b = harness.start("b", level(system, svc["other"], "read_only"))
    second = b.result()  # finishes while ``a`` still holds its company lock
    assert not a.done.is_set()
    gate.open()
    check_invariants(start, [a.result(), second])


def test_control_without_the_company_lock_both_admins_are_lost(harness, svc, monkeypatch):
    """Proves the tests above can detect the failure the lock prevents."""

    class Unlocked:
        class objects:
            @staticmethod
            def select_for_update(**kwargs):
                return services_company.objects

    services_company = services.Company
    monkeypatch.setattr(services, "Company", Unlocked)
    system = Actor.system()
    a, gate_a = harness.start_paused(
        "a", level(system, svc["admin2"], "user"), services, "_log"
    )
    b, gate_b = harness.start_paused("b", level(system, svc["admin"], "user"), services, "_log")
    gate_a.open()
    gate_b.open()
    a.result(), b.result()
    assert admins(svc["c1"]) == 0
