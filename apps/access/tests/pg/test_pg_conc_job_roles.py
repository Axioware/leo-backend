"""
Stage 7.3 fix, step 1 (P1): job-role assignment and removal take the company
lock first, like the access services. Deadlock retry is switched off
(conftest), so nothing can hide a lock-order fault here.
"""

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.access import services
from apps.access.actors import Actor
from apps.access.services import change_access_level, set_membership_status
from apps.accounts import services as account_services
from apps.accounts.models import CompanyMembership, MembershipJobRole
from apps.accounts.services import assign_job_role, unassign_job_role

from .concurrency import baseline, check_invariants, evidence

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()

# Measured after the fix: two more than before (company id read, company lock).
QUERY_BOUNDS = {"assign": 10, "assign_again": 7, "unassign": 9, "unassign_again": 7}

# name: (status before, the concurrent access-service call)
CHANGES = {
    "removal": ("active", lambda m: set_membership_status(SYSTEM, m, "removed")),
    "activation": ("pending", lambda m: set_membership_status(SYSTEM, m, "active")),
    "reactivation": ("removed", lambda m: set_membership_status(SYSTEM, m, "active")),
    "level_change": ("active", lambda m: change_access_level(SYSTEM, m, "read_only")),
}


def race(harness, first, first_module, first_func, second):
    """``first`` pauses holding its locks; ``second`` must wait at the company row."""
    a, gate = harness.start_paused("a", first, first_module, first_func)
    b = harness.start("b", second)
    harness.wait_blocked(b, by=a)
    assert '"accounts_company"' in harness.waiting_query(b)
    gate.open()
    return a, b


def in_status(member, status):
    CompanyMembership.objects.filter(pk=member.pk).update(status=status)
    return member


def held():
    return MembershipJobRole.objects.count()


@pytest.mark.parametrize("name", CHANGES)
def test_assignment_first_then_membership_change(harness, roles, svc, name):
    before, change = CHANGES[name]
    member, role = in_status(svc["user"], before), roles["a_sales"]
    start = baseline()
    a, b = race(
        harness,
        lambda: assign_job_role(member, role), account_services, "_lock",
        lambda: change(member),
    )
    if before == "removed":  # still removed when the assignment checked it
        assert a.failure().code == "membership_removed"
        assert held() == 0
    else:
        assert a.result()[1] is True
        assert held() == 1
    check_invariants(start, [b.result()])


@pytest.mark.parametrize("name", CHANGES)
def test_membership_change_first_then_assignment(harness, roles, svc, name):
    before, change = CHANGES[name]
    member, role = in_status(svc["user"], before), roles["a_sales"]
    start = baseline()
    a, b = race(
        harness,
        lambda: change(member), services, "_log",
        lambda: assign_job_role(member, role),
    )
    result = a.result()
    if name == "removal":
        error = b.failure()
        assert isinstance(error, ValidationError) and error.code == "membership_removed"
        assert held() == 0
    else:
        assert b.result()[1] is True  # re-read the committed membership
        assert held() == 1
    check_invariants(start, [result])


@pytest.mark.parametrize("removal_first", [False, True], ids=["unassign_first", "removal_first"])
def test_unassignment_against_membership_removal(harness, roles, svc, removal_first):
    member, role = svc["user"], roles["a_sales"]
    assign_job_role(member, role)
    start = baseline()

    def unassign():
        return unassign_job_role(member, role)

    def remove():
        return set_membership_status(SYSTEM, member, "removed")

    if removal_first:
        a, b = race(harness, remove, services, "_log", unassign)
        result = a.result()
        assert b.failure().code == "membership_removed"
        assert held() == 1  # history of a removed membership is kept
    else:
        a, b = race(harness, unassign, account_services, "_lock", remove)
        assert a.result() is True
        result = b.result()
        assert held() == 0
    check_invariants(start, [result])


def test_concurrent_assignments_of_one_role_create_one_row(harness, roles, svc):
    member, role = svc["user"], roles["a_sales"]

    def assign():
        return assign_job_role(member, role)

    a, b = race(harness, assign, account_services, "_lock", assign)
    assert [a.result()[1], b.result()[1]] == [True, False]
    assert held() == 1


def test_a_role_of_another_company_is_still_refused(harness, roles, svc):
    start = baseline()
    error = harness.start(
        "a", lambda: assign_job_role(svc["user"], roles["b_sales"])
    ).failure()
    assert isinstance(error, ValidationError) and error.code == "cross_company_job_role"
    assert held() == 0
    check_invariants(start, [])


def test_job_role_lock_order_and_query_counts(roles, svc):
    member, role = svc["user"], roles["a_sales"]
    measured = {}
    for name, call in (
        ("assign", lambda: assign_job_role(member, role)),
        ("assign_again", lambda: assign_job_role(member, role)),
        ("unassign", lambda: unassign_job_role(member, role)),
        ("unassign_again", lambda: unassign_job_role(member, role)),
    ):
        with CaptureQueriesContext(connection) as ctx:
            call()
        statements = [q["sql"] for q in ctx.captured_queries]
        locks = [s.split(' FROM "')[1].split('"')[0] for s in statements
                 if "FOR UPDATE" in s or "FOR NO KEY UPDATE" in s]
        measured[name] = len(statements)
        evidence(f"job role {name}: queries={len(statements)} locks={locks}")
        assert locks == ["accounts_company", "accounts_companymembership", "accounts_jobrole"]
    assert all(measured[k] <= QUERY_BOUNDS[k] for k in QUERY_BOUNDS), measured
