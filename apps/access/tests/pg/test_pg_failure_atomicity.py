"""Stage 7.3: a failure anywhere in a change leaves nothing behind."""

import pytest
from django.contrib.admin.models import LogEntry
from django.db import DatabaseError, IntegrityError

from apps.access import services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)

from ..admin_support import form_errors, post_change
from .concurrency import baseline, check_invariants, evidence, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()


class Boom(RuntimeError):
    pass


def boom():
    raise Boom("injected")


def fail_after_audit_row(monkeypatch, number):
    real, calls = services._log, []

    def log(*args, **kwargs):
        entry = real(*args, **kwargs)
        calls.append(entry)
        if len(calls) == number:
            boom()
        return entry

    monkeypatch.setattr(services, "_log", log)


@pytest.mark.parametrize(
    "call, fail_at",
    [
        (lambda t: change_access_level(SYSTEM, t, "read_only"), 1),
        (lambda t: set_membership_status(SYSTEM, t, "removed"), 1),
        (lambda t: set_permission_overrides(SYSTEM, t, [
            OverrideSpec(c, "deny") for c in ("leads.view", "leads.create", "leads.edit")
        ]), 2),
    ],
    ids=["level", "status", "replace_all_after_first_row"],
)
def test_a_failing_audit_write_rolls_everything_back(svc, monkeypatch, call, fail_at):
    start = baseline()
    fail_after_audit_row(monkeypatch, fail_at)
    with pytest.raises(Boom):
        call(svc["user"])
    check_invariants(start, [])


@pytest.mark.parametrize(
    "call",
    [
        lambda t: change_access_level(SYSTEM, t, "read_only"),
        lambda t: set_permission_override(SYSTEM, t, OverrideSpec("leads.delete", "grant")),
    ],
    ids=["level_change", "override"],
)
def test_a_killed_backend_leaves_nothing_behind(harness, svc, call):
    target = svc["user"]
    start = baseline()
    worker, gate = harness.start_paused("a", lambda: call(target), services, "_log")
    assert sql("SELECT pg_terminate_backend(%s)", [worker.pid])[0][0] is True  # our own
    gate.open()
    error = worker.failure()
    assert isinstance(error, DatabaseError), repr(error)
    evidence(f"terminated backend: {type(error).__name__} sqlstate={sqlstate(error)}")
    check_invariants(start, [])
    # Its locks are gone: the same change now goes through.
    check_invariants(start, [harness.start("b", lambda: call(target)).result()])


def test_a_deferred_foreign_key_failure_at_commit_rolls_back(harness, svc):
    target = svc["user"]
    start = baseline()

    def corrupt():
        sql(
            "UPDATE access_membershippermission SET permission_id = gen_random_uuid() "
            "WHERE membership_id = %s",
            [target.pk],
        )

    harness.hook(services, "_log", "a", after=corrupt)
    error = harness.start(
        "a",
        lambda: set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "grant")),
    ).failure()
    assert isinstance(error, IntegrityError) and sqlstate(error) == "23503"
    evidence("deferred FK at commit: sqlstate=23503")
    check_invariants(start, [])


def test_a_waiter_proceeds_from_the_old_state_after_a_rollback(harness, svc):
    target = svc["user"]
    start = baseline()
    gate = harness.gate()

    def pause_then_fail():
        gate.pause()
        boom()

    harness.hook(services, "_log", "a", after=pause_then_fail)
    a = harness.start("a", lambda: change_access_level(SYSTEM, target, "read_only"))
    harness.wait_reached(gate, a)
    b = harness.start("b", lambda: change_access_level(SYSTEM, target, "admin"))
    harness.wait_blocked(b, by=a)
    gate.open()
    assert isinstance(a.failure(), Boom)
    result = b.result()
    assert [e.old_value for e in result.log_entries] == ["user"]
    check_invariants(start, [result])


def test_a_failed_admin_submission_writes_nothing(svc, op_client, injector):
    target = svc["user"]
    start = baseline()
    entries = LogEntry.objects.count()
    # Calls 1-2 are the form's dry run; 4 is the second real step.
    injector.fail_on(4, AccessValidationError("injected", "boom"))
    response = post_change(op_client, target, status="removed", access_level="read_only")
    assert response.status_code == 200
    assert any("injected" in e for e in form_errors(response))
    assert injector.calls >= 4
    assert LogEntry.objects.count() == entries
    check_invariants(start, [])
