"""
The retry rules, on any database, with stand-in errors. Real deadlocks are in
apps/access/tests/pg/test_pg_retry.py.
"""

import logging
from types import SimpleNamespace

import pytest
from django.db import (
    DatabaseError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
    transaction,
)

from apps.common import retry

pytestmark = pytest.mark.django_db(transaction=True)


def database_error(sqlstate=None, kind=OperationalError):
    """A Django error whose cause carries ``sqlstate``, like a psycopg one."""
    cause = Exception("driver error")
    cause.sqlstate = sqlstate
    error = kind("database error")
    error.__cause__ = cause
    return error


@pytest.fixture
def sleeps(monkeypatch):
    slept = []

    def sleep(seconds):
        assert not transaction.get_connection().in_atomic_block, "slept in a transaction"
        slept.append(seconds)

    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=sleep))
    return slept


def operation(*failures):
    """A service that raises ``failures`` in turn and then returns "done"."""
    calls, remaining = [], list(failures)

    @retry.retry_on_deadlock
    def run(secret):
        calls.append(transaction.get_connection().in_atomic_block)
        with transaction.atomic():
            if remaining:
                raise remaining.pop(0)
        return "done"

    return run, calls


@pytest.mark.parametrize("deadlocks", [1, 2])
def test_it_retries_a_deadlock_until_it_succeeds(sleeps, caplog, deadlocks):
    run, calls = operation(*[database_error("40P01") for _ in range(deadlocks)])
    with caplog.at_level(logging.WARNING, "apps.common.retry"):
        assert run("person@example.com") == "done"
    assert len(calls) == deadlocks + 1
    assert len(sleeps) == deadlocks
    for delay, base in zip(sleeps, (0.05, 0.2)):
        assert base <= delay <= base * 1.5
    assert len(caplog.records) == deadlocks
    assert "person@example.com" not in caplog.text and "database error" not in caplog.text


def test_three_deadlocks_raise_the_last_original_error(sleeps):
    errors = [database_error("40P01") for _ in range(3)]
    run, calls = operation(*errors)
    with pytest.raises(OperationalError) as raised:
        run("x")
    assert raised.value is errors[-1]
    assert len(calls) == 3 and len(sleeps) == 2  # no sleep after the last one


@pytest.mark.parametrize(
    "error",
    [
        database_error("55P03"),
        database_error("57014"),
        database_error("40001"),
        database_error("08006"),  # connection failure
        database_error("57P01"),  # server terminated the connection
        database_error(None),  # lost connection: no SQLSTATE
        database_error("23505", IntegrityError),
        database_error("23503", IntegrityError),
        database_error("42601", ProgrammingError),
        database_error("XX000", DatabaseError),
        InterfaceError("connection already closed"),
        OperationalError("deadlock detected"),  # the words alone prove nothing
        ValueError("validation"),
        PermissionError("denied"),
    ],
    ids=lambda e: f"{type(e).__name__}-{getattr(e.__cause__, 'sqlstate', None)}",
)
def test_nothing_else_is_retried(sleeps, error):
    run, calls = operation(error)
    with pytest.raises(type(error)) as raised:
        run("x")
    assert raised.value is error
    assert len(calls) == 1 and sleeps == []


def test_no_retry_inside_the_callers_transaction(sleeps):
    error = database_error("40P01")
    run, calls = operation(error)
    with pytest.raises(OperationalError) as raised:
        with transaction.atomic():
            run("x")
    assert raised.value is error
    assert calls == [True] and sleeps == []


def test_no_retry_when_the_caller_manages_the_transaction_by_hand(sleeps):
    run, calls = operation(database_error("40P01"))
    transaction.set_autocommit(False)
    try:
        with pytest.raises(OperationalError):
            run("x")
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)
    assert len(calls) == 1 and sleeps == []
