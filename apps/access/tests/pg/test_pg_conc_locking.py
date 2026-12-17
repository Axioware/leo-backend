"""Stage 7.3: lock ordering, deadlocks and query behaviour."""

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.access import services
from apps.access.actors import Actor
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts import services as account_services
from apps.accounts.models import JobRole, MembershipJobRole
from apps.accounts.services import assign_job_role

from .concurrency import baseline, check_invariants, evidence, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()

# Measured after the P2/P3 fix; includes transaction and savepoint statements Django records.
QUERY_BOUNDS = {
    # "status" is a removal: +1 since Stage 8 to look up the member's team links.
    "level": 9, "level_noop": 6, "status": 9,
    "override": 12, "override_update": 13, "override_clear": 11, "override_replace": 15,
}


def write(target, code, effect="deny"):
    return lambda: set_permission_override(SYSTEM, target, OverrideSpec(code, effect))


def test_job_role_assignment_and_status_change_do_not_deadlock(harness, roles, svc):
    """P1 regression: assignment and status change both start at the company lock."""
    member, role = svc["user"], roles["a_sales"]
    start = baseline()
    assign, gate = harness.start_paused(
        "assign", lambda: assign_job_role(member, role), account_services, "_lock"
    )
    remove = harness.start("remove", lambda: set_membership_status(SYSTEM, member, "removed"))
    harness.wait_blocked(remove, by=assign)
    assert '"accounts_company"' in harness.waiting_query(remove)
    gate.open()
    _, created = assign.result()
    result = remove.result()
    member.refresh_from_db()
    assert created and member.status == "removed"
    assert MembershipJobRole.objects.count() == 1  # kept as history
    check_invariants(start, [result])


@pytest.mark.parametrize("deactivate_first", [False, True], ids=["assign_first", "deactivate_first"])
def test_role_deactivation_and_assignment_serialise(harness, roles, svc, deactivate_first):
    member, role = svc["user"], roles["a_sales"]

    def deactivate(pause=None):
        with transaction.atomic():
            JobRole.objects.filter(pk=role.pk).update(is_active=False)
            if pause:
                pause()

    if deactivate_first:
        gate = harness.gate()
        a = harness.start("a", lambda: deactivate(gate.pause))
        harness.wait_reached(gate, a)
        b = harness.start("b", lambda: assign_job_role(member, role))
        harness.wait_blocked(b, by=a)
        gate.open()
        a.result()
        assert b.failure().code == "job_role_inactive"
        assert not MembershipJobRole.objects.exists()
    else:
        a, gate = harness.start_paused(
            "a", lambda: assign_job_role(member, role), account_services, "_lock"
        )
        b = harness.start("b", deactivate)
        harness.wait_blocked(b, by=a)
        gate.open()
        _, created = a.result()
        b.result()
        assert created and MembershipJobRole.objects.count() == 1


def test_override_writes_in_two_companies_do_not_deadlock(harness, svc):
    """P2 regression: each writes the permission the other already overrides."""
    one, two = svc["user"], svc["other"]
    write(one, "leads.delete")()
    write(two, "leads.create")()
    start = baseline()
    a, gate_a = harness.start_paused("a", write(one, "leads.create"), services, "_log")
    b, gate_b = harness.start_paused("b", write(two, "leads.delete"), services, "_log")
    gate_a.open()
    gate_b.open()
    outcomes = {w.name: w.outcome() for w in (a, b)}
    states = {name: sqlstate(e) for name, (_, e) in outcomes.items() if e}
    evidence(f"P2 deadlock errors={states}")
    assert all(e is None for _, e in outcomes.values()), outcomes
    check_invariants(start, [value for value, _ in outcomes.values()])


def test_override_writes_in_two_companies_do_not_wait_for_each_other(harness, svc):
    """P2. Both change their own existing override of the same permission."""
    one, two = svc["user"], svc["other"]
    write(one, "leads.delete")()
    write(two, "leads.delete")()
    start = baseline()
    a, gate = harness.start_paused("a", write(one, "leads.delete", "grant"), services, "_log")
    b = harness.start("b", write(two, "leads.delete", "grant"))
    state = harness.blocked_or_done(b, by=a)
    evidence(f"P2 wait second_company={state}")
    assert state == "done" and not a.done.is_set()
    gate.open()
    check_invariants(start, [a.result(), b.result()])


ROW_LOCKS = ("FOR UPDATE", "FOR NO KEY UPDATE", "FOR SHARE")


def locking_statements(call):
    with CaptureQueriesContext(connection) as ctx:
        call()
    statements = [q["sql"] for q in ctx.captured_queries]
    return statements, [s for s in statements if any(lock in s for lock in ROW_LOCKS)]


def table_of(statement):
    return statement.split(' FROM "')[1].split('"')[0]


def test_lock_order_is_company_then_target_then_actor(svc):
    admin, target = svc["admin"], svc["user"]
    set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "grant"))
    calls = {
        "change_access_level": lambda: change_access_level(Actor.api(admin), target, "read_only"),
        "set_membership_status": lambda: set_membership_status(Actor.api(admin), target, "removed"),
        "set_permission_override": lambda: set_permission_override(
            Actor.api(admin), svc["manager"], OverrideSpec("leads.delete", "grant")
        ),
    }
    for name, call in calls.items():
        _, locks = locking_statements(call)
        evidence(f"lock order {name}: {[table_of(s) for s in locks]}")
        expected = [
            "accounts_company", "accounts_companymembership", "accounts_companymembership",
        ]
        if name == "set_permission_override":
            expected += ["access_membershippermission", "access_permission"]
        assert [table_of(s) for s in locks] == expected
        assert target.company_id.hex in locks[0]
        assert locks[0].endswith("FOR NO KEY UPDATE")
        if name == "set_permission_override":
            assert locks[3].endswith('FOR UPDATE OF "access_membershippermission"')
            assert locks[4].endswith('ORDER BY "code" FOR SHARE')
        for extra in locks[3:]:
            evidence(f"  override lock SQL: {extra[extra.index(' FROM '):]}")


def test_query_counts_stay_bounded(svc):
    admin, target = svc["admin"], svc["user"]
    actor = Actor.api(admin)
    measured = {}
    for name, call in {
        "level": lambda: change_access_level(actor, target, "read_only"),
        "level_noop": lambda: change_access_level(actor, target, "read_only"),
        "override": lambda: set_permission_override(actor, target, OverrideSpec("leads.view", "deny")),
        "override_update": lambda: set_permission_override(
            actor, target, OverrideSpec("leads.view", "grant")
        ),
        "override_clear": lambda: clear_permission_override(actor, target, "leads.view"),
        "override_replace": lambda: set_permission_overrides(
            actor, target, [OverrideSpec("leads.create", "deny"), OverrideSpec("leads.edit", "deny")]
        ),
        "status": lambda: set_membership_status(actor, target, "removed"),
    }.items():
        statements, _ = locking_statements(call)
        measured[name] = len(statements)
    evidence(f"query counts {measured}")
    assert all(measured[k] <= QUERY_BOUNDS[k] for k in QUERY_BOUNDS), measured


def test_transactions_are_read_committed(harness):
    def isolation():
        with transaction.atomic():
            return sql("SHOW transaction_isolation")[0][0]

    assert harness.start("a", isolation).result() == "read committed"
