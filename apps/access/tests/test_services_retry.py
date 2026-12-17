"""
Every access and job-role service runs again, whole, after a deadlock. The
deadlock here is a stand-in raised after real writes (any database); real ones
are in tests/pg/test_pg_retry.py.
"""

from types import SimpleNamespace

import pytest
from django.db import OperationalError, connection, transaction

from apps.access import actors, services
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import OverrideSpec
from apps.accounts import services as account_services
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole
from apps.common import retry

pytestmark = pytest.mark.django_db(transaction=True)

SYSTEM = actors.Actor.system()


def deadlock():
    cause = Exception("driver error")
    cause.sqlstate = "40P01"
    error = OperationalError("deadlock detected")
    error.__cause__ = cause
    return error


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=lambda seconds: None))


def fail_after(monkeypatch, owner, name, times):
    """Let ``owner.name`` do its work, then raise a deadlock, ``times`` times."""
    real, calls = getattr(owner, name), []

    def wrapper(*args, **kwargs):
        value = real(*args, **kwargs)
        calls.append(value)
        if len(calls) <= times:
            raise deadlock()
        return value

    monkeypatch.setattr(owner, name, wrapper)
    return calls


def state():
    return (
        list(CompanyMembership.objects.order_by("pk").values()),
        list(MembershipPermission.objects.order_by("pk").values()),
        list(MembershipJobRole.objects.order_by("pk").values()),
        list(AccessChangeLog.objects.order_by("pk").values()),
    )


def access_case(world, name):
    target = world["user"]
    grant = OverrideSpec("leads.delete", "grant")
    if name == "clear":
        services.set_permission_override(SYSTEM, target, grant)
    return {
        "level": lambda: services.change_access_level(SYSTEM, target, "read_only"),
        "status": lambda: services.set_membership_status(SYSTEM, target, "removed"),
        "replace": lambda: services.set_permission_overrides(SYSTEM, target, [grant]),
        "set": lambda: services.set_permission_override(SYSTEM, target, grant),
        "clear": lambda: services.clear_permission_override(SYSTEM, target, "leads.delete"),
    }[name]


ACCESS = ["level", "status", "replace", "set", "clear"]


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("name", ACCESS)
def test_an_access_service_succeeds_after_deadlocks_with_one_audit_row(
    world, monkeypatch, name, failures
):
    call = access_case(world, name)
    before = AccessChangeLog.objects.count()
    opened = fail_after(monkeypatch, services, "_open", 0)  # just counts attempts
    logged = fail_after(monkeypatch, services, "_log", failures)
    result = call()
    assert result.changed and len(opened) == failures + 1 and len(logged) == failures + 1
    assert AccessChangeLog.objects.count() == before + 1
    assert [e.pk for e in result.log_entries] == [logged[-1].pk]


@pytest.mark.parametrize("name", ACCESS)
def test_an_access_service_gives_up_after_three_and_changes_nothing(world, monkeypatch, name):
    call = access_case(world, name)
    before = state()
    logged = fail_after(monkeypatch, services, "_log", 99)
    with pytest.raises(OperationalError):
        call()
    assert len(logged) == 3
    assert state() == before


@pytest.mark.parametrize("name", ACCESS)
def test_an_access_service_does_not_retry_in_the_callers_transaction(world, monkeypatch, name):
    call = access_case(world, name)
    logged = fail_after(monkeypatch, services, "_log", 99)
    with transaction.atomic():
        before = state()
        with pytest.raises(OperationalError):
            call()
        assert len(logged) == 1
        assert state() == before  # the caller's transaction is still usable
        JobRole.objects.create(company=world["c1"], name="Kept", slug="kept")
    assert JobRole.objects.filter(slug="kept").exists()


def test_every_attempt_reads_locks_and_validates_again(world, monkeypatch):
    statements = [[]]

    def record(execute, sql, params, many, context):
        if sql.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            statements[-1].append(sql)
        return execute(sql, params, many, context)

    real_open = services._open

    def new_attempt(*args):
        statements.append([])
        return real_open(*args)

    monkeypatch.setattr(services, "_open", new_attempt)
    fail_after(monkeypatch, services, "_log", 2)
    with connection.execute_wrapper(record):
        services.set_permission_override(
            SYSTEM, world["user"], OverrideSpec("leads.delete", "grant")
        )
    _, first, second, third = statements
    assert first == second == third
    for table in ("accounts_company", "access_permission", "access_membershippermission"):
        assert any(f'"{table}"' in sql for sql in first)


def test_a_one_shot_iterable_of_specs_survives_a_retry(world, monkeypatch):
    """The specs are read once, outside the retried function."""
    fail_after(monkeypatch, services, "_log", 1)
    specs = (OverrideSpec(code, "deny") for code in ("leads.view", "leads.create"))
    result = services.set_permission_overrides(SYSTEM, world["user"], specs)
    assert len(result.log_entries) == 2
    assert MembershipPermission.objects.filter(membership=world["user"]).count() == 2


@pytest.mark.parametrize(
    "call, error",
    [
        (lambda w: services.change_access_level(SYSTEM, w["user"], "nonsense"),
         AccessValidationError),
        (lambda w: services.change_access_level(actors.Actor.api(w["user"]), w["ro"], "user"),
         AccessDenied),
        (lambda w: services.set_permission_override(
            SYSTEM, w["user"], OverrideSpec("contract_templates.switch", "grant")),
         AccessValidationError),
    ],
    ids=["validation", "authorization", "override_rule"],
)
def test_refusals_are_not_retried(world, monkeypatch, call, error):
    opened = fail_after(monkeypatch, services, "_open", 0)
    with pytest.raises(error):
        call(world)
    assert len(opened) == 1


@pytest.fixture
def role(world):
    return JobRole.objects.create(company=world["c1"], name="Sales", slug="sales")


@pytest.mark.parametrize("failures", [1, 2])
def test_job_role_services_succeed_after_deadlocks(world, role, monkeypatch, failures):
    member = world["user"]
    # The assignment is saved inside a savepoint: fail there, after the INSERT.
    saved = fail_after(monkeypatch, MembershipJobRole, "save", failures)
    _, created = account_services.assign_job_role(member, role)
    assert created and len(saved) == failures + 1
    assert MembershipJobRole.objects.count() == 1

    deleted = fail_after(monkeypatch, MembershipJobRole, "delete", failures)
    assert account_services.unassign_job_role(member, role) is True
    assert len(deleted) == failures + 1 and not MembershipJobRole.objects.exists()


@pytest.mark.parametrize("operation", ["assign_job_role", "unassign_job_role"])
def test_job_role_services_give_up_and_respect_the_callers_transaction(
    world, role, monkeypatch, operation
):
    member = world["user"]
    if operation == "unassign_job_role":
        account_services.assign_job_role(member, role)
    before = state()
    attempts = fail_after(monkeypatch, account_services, "_lock", 99)
    with pytest.raises(OperationalError):
        getattr(account_services, operation)(member, role)
    assert len(attempts) == 3 and state() == before
    with pytest.raises(OperationalError), transaction.atomic():
        getattr(account_services, operation)(member, role)
    assert len(attempts) == 4 and state() == before
