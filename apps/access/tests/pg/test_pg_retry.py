"""
Stage 7.3 fix, step 4A: REAL deadlocks against the services, with retry on.

The services now lock in a consistent order, so the deadlocks are made by a
deliberately wrong transaction: it holds a row the service needs and then asks
for the company the service holds. The service started waiting first, so its
deadlock check runs first and PostgreSQL picks it as the victim.
"""

import collections
from types import SimpleNamespace

import pytest
from django.db import OperationalError, connection, transaction

from apps.access import services
from apps.access.actors import Actor
from apps.access.models import MembershipPermission
from apps.access.services import OverrideSpec
from apps.accounts import services as account_services
from apps.accounts.models import CompanyMembership, MembershipJobRole
from apps.common import retry

from .concurrency import baseline, check_invariants, evidence, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
GRANT = OverrideSpec("leads.delete", "grant")


@pytest.fixture(autouse=True)
def retry_on(_deadlock_retry_off, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)


def rogue(harness, held_row, company_id, then=None):
    """Lock ``held_row``; once released, lock the company (the wrong order)."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql(f"SELECT 1 FROM {held_row[0]} WHERE id = %s FOR UPDATE", [held_row[1]])
            gate.pause()
            sql("SELECT 1 FROM accounts_company WHERE id = %s FOR UPDATE", [company_id])
            if then:
                then()

    worker = harness.start("rogue", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def attempts_of(harness, module, name):
    seen = []
    harness.hook(module, name, "service", before=lambda: seen.append(1))
    return seen


def recorded(statements, call):
    """Run ``call``, noting the SQL of each statement this worker sends."""

    def wrapper(execute, text, params, many, context):
        if text.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            statements[-1].append(text)
        return execute(text, params, many, context)

    def run():
        with connection.execute_wrapper(wrapper):
            return call()

    return run


def deadlocked(harness, svc, service_call, *, held_row=None, then=None):
    """Start the service against the rogue and make them deadlock."""
    held_row = held_row or ("accounts_companymembership", svc["user"].pk)
    other, gate = rogue(harness, held_row, svc["c1"].pk, then)
    service = harness.start("service", service_call)
    harness.wait_blocked(service, by=other)
    waiting = harness.waiting_query(service)
    gate.open()
    return other, service, waiting


def make_pending(member):
    """A never-activated member with one stored grant (so activation really replays)."""

    def setup():
        CompanyMembership.objects.filter(pk=member.pk).update(status="pending", joined_at=None)
        services.set_permission_override(SYSTEM, member, GRANT)

    return setup


# name: (module, per-attempt function, setup, call, audit rows expected)
def cases(svc, role):
    member = svc["user"]
    return {
        # Approval and the first-activation check, both under the company lock.
        "approve_pending_access": (
            services, "_open", make_pending(member),
            lambda: services.approve_pending_access(
                SYSTEM, member, services.pending_access_version(member)), 2),
        "activate_pending_member": (
            services, "_open", make_pending(member),
            lambda: services.set_membership_status(SYSTEM, member, "active"), 1),
        "change_access_level": (
            services, "_open", None,
            lambda: services.change_access_level(SYSTEM, member, "read_only"), 1),
        "set_membership_status": (
            services, "_open", None,
            lambda: services.set_membership_status(SYSTEM, member, "removed"), 1),
        "set_permission_overrides": (
            services, "_open", None,
            lambda: services.set_permission_overrides(SYSTEM, member, [GRANT]), 1),
        "set_permission_override": (
            services, "_open", None,
            lambda: services.set_permission_override(SYSTEM, member, GRANT), 1),
        "clear_permission_override": (
            services, "_open",
            lambda: services.set_permission_override(SYSTEM, member, GRANT),
            lambda: services.clear_permission_override(SYSTEM, member, GRANT.code), 1),
        "assign_job_role": (
            account_services, "_lock", None,
            lambda: account_services.assign_job_role(member, role), 0),
        "unassign_job_role": (
            account_services, "_lock",
            lambda: account_services.assign_job_role(member, role),
            lambda: account_services.unassign_job_role(member, role), 0),
    }


NAMES = [
    "change_access_level", "set_membership_status", "set_permission_overrides",
    "set_permission_override", "clear_permission_override", "assign_job_role",
    "unassign_job_role", "approve_pending_access", "activate_pending_member",
]


@pytest.mark.parametrize("name", NAMES)
def test_a_real_deadlock_is_retried_and_succeeds(harness, svc, roles, monkeypatch, name):
    module, per_attempt, setup, call, audit_rows = cases(svc, roles["a_sales"])[name]
    if setup:
        setup()
    start = baseline()
    statements = [[]]
    harness.hook(module, per_attempt, "service", before=lambda: statements.append([]))
    at_sleep = []

    def sleep(seconds):  # runs in the service's thread, on its connection
        # Sent on the driver connection, so ``recorded`` does not see it.
        held = connection.connection.execute(
            "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() "
            "AND locktype IN ('transactionid', 'tuple')"
        ).fetchone()[0]
        at_sleep.append((connection.in_atomic_block, held))

    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=sleep))
    other, service, _ = deadlocked(harness, svc, recorded(statements, call))
    other.result()  # the rogue won and committed
    value = service.result()
    assert at_sleep == [(False, 0)]  # rolled back before waiting

    _, first, second = statements  # exactly two attempts
    assert second[: len(first)] == first  # the retry began again from the top
    assert len(second) > len(first)
    results = [value] if audit_rows else []
    assert sum(len(r.log_entries) for r in results) == audit_rows
    check_invariants(start, results)
    member = CompanyMembership.objects.get(pk=svc["user"].pk)
    assert {
        "change_access_level": member.access_level == "read_only",
        "set_membership_status": member.status == "removed",
        "set_permission_overrides": member.permission_overrides.count() == 1,
        "set_permission_override": member.permission_overrides.count() == 1,
        "clear_permission_override": member.permission_overrides.count() == 0,
        "assign_job_role": MembershipJobRole.objects.count() == 1,
        "unassign_job_role": MembershipJobRole.objects.count() == 0,
        "approve_pending_access": services.AccessChangeLog.objects.filter(
            target=member, kind="approved"
        ).count() == 2,
        "activate_pending_member": member.status == "active" and member.joined_at is not None,
    }[name]
    evidence(f"real deadlock {name}: retried, attempts=2")


@pytest.mark.parametrize("attempts", [3, 1], ids=["retry_on", "retry_off"])
def test_a_real_deadlock_raised_by_commit(harness, svc, operator, monkeypatch, attempts):
    """
    The audit row's operator foreign key is deferred, so it is checked, and the
    operator's user row locked, only during COMMIT.
    """
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", attempts)
    start = baseline()
    tries = attempts_of(harness, services, "_open")
    other, service, waiting = deadlocked(
        harness, svc,
        lambda: services.change_access_level(Actor.django_admin(operator), svc["user"], "read_only"),
        held_row=("accounts_user", operator.pk),
    )
    assert waiting == "COMMIT"
    other.result()
    if attempts == 1:
        assert sqlstate(service.failure()) == "40P01"
        check_invariants(start, [])
    else:
        check_invariants(start, [service.result()])
    assert len(tries) == min(attempts, 2)
    evidence(f"deadlock at COMMIT: attempts={len(tries)} max={attempts}")


def test_the_retry_validates_against_what_changed_meanwhile(harness, svc):
    start = baseline()
    tries = attempts_of(harness, services, "_open")
    other, service, _ = deadlocked(
        harness, svc,
        lambda: services.change_access_level(SYSTEM, svc["user"], "read_only"),
        then=lambda: sql(
            "UPDATE accounts_companymembership SET status = 'removed' WHERE id = %s",
            [svc["user"].pk],
        ),
    )
    other.result()
    error = service.failure()
    assert error.code == "target_removed" and len(tries) == 2
    member = CompanyMembership.objects.get(pk=svc["user"].pk)
    assert member.access_level == "user"
    assert not services.AccessChangeLog.objects.exclude(pk__in=start["log_ids"]).exists()


def test_a_retry_finding_the_change_already_made_logs_nothing(harness, svc):
    start = baseline()
    other, service, _ = deadlocked(
        harness, svc,
        lambda: services.change_access_level(SYSTEM, svc["user"], "read_only"),
        then=lambda: sql(
            "UPDATE accounts_companymembership SET access_level = 'read_only' WHERE id = %s",
            [svc["user"].pk],
        ),
    )
    other.result()
    result = service.result()
    assert result.changed is False and result.log_entries == ()
    assert not services.AccessChangeLog.objects.exclude(pk__in=start["log_ids"]).exists()


@pytest.mark.parametrize("name", ["change_access_level", "set_permission_override",
                                  "assign_job_role"])
def test_a_real_deadlock_in_the_callers_transaction_is_not_retried(harness, svc, roles, name):
    module, per_attempt, _, call, _ = cases(svc, roles["a_sales"])[name]
    start = baseline()
    tries = attempts_of(harness, module, per_attempt)

    def outer():
        with transaction.atomic():
            call()

    other, service, _ = deadlocked(harness, svc, outer)
    other.result()
    assert sqlstate(service.failure()) == "40P01"
    assert len(tries) == 1
    check_invariants(start, [])
    assert not MembershipPermission.objects.filter(membership=svc["user"]).exists()
    assert not MembershipJobRole.objects.exists()


@pytest.mark.parametrize("code", ["40P01", "55P03", "57014", "40001", "23505", "23503", "XX000"])
def test_only_40p01_from_postgresql_is_retried(harness, svc, code):
    start = baseline()
    tries = attempts_of(harness, services, "_open")

    def raise_it():
        sql(f"DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '{code}'; END $$")

    harness.hook(services, "_log", "service", after=raise_it)
    error = harness.start(
        "service", lambda: services.change_access_level(SYSTEM, svc["user"], "read_only")
    ).failure()
    assert sqlstate(error) == code
    assert len(tries) == (3 if code == "40P01" else 1)
    check_invariants(start, [])  # no audit row or change from any attempt


def test_a_killed_connection_is_not_retried(harness, svc):
    start = baseline()
    tries = attempts_of(harness, services, "_open")
    worker, gate = harness.start_paused(
        "service",
        lambda: services.change_access_level(SYSTEM, svc["user"], "read_only"),
        services, "_log",
    )
    sql("SELECT pg_terminate_backend(%s)", [worker.pid])  # our own
    gate.open()
    assert isinstance(worker.failure(), OperationalError)
    assert len(tries) == 1
    check_invariants(start, [])


def test_stress_concurrent_services_with_retry_on(harness, svc, roles, operator):
    """Level change by an operator, an override write and a job-role change at once."""
    member, role = svc["user"], roles["a_sales"]
    tally = collections.Counter()
    for round_no in range(20):
        CompanyMembership.objects.filter(pk=member.pk).update(access_level="user")
        MembershipPermission.objects.filter(membership=member).delete()
        MembershipJobRole.objects.filter(membership=member).delete()
        start = baseline()
        calls = [
            lambda: services.change_access_level(Actor.django_admin(operator), member, "read_only"),
            lambda: services.set_permission_override(
                Actor.api(svc["admin"]), member, OverrideSpec("leads.view", "deny")),
            lambda: account_services.assign_job_role(member, role),
        ]
        workers = [harness.start(f"w{i}", calls[(i + round_no) % 3]) for i in range(3)]
        values = [w.result() for w in workers]
        results = [v for v in values if isinstance(v, services.AccessResult)]
        assert len(results) == 2
        check_invariants(start, results)
        assert MembershipJobRole.objects.count() == 1
        tally["rounds"] += 1
    evidence(f"mixed services with retry on: {dict(tally)}")
