"""
The admin's handling of a deadlock, with a stand-in error (any database). Real
ones, including at COMMIT, are in tests/pg/test_pg_admin_deadlock.py.
"""

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.db import DatabaseError, OperationalError, transaction

from apps.access import admin as access_admin
from apps.access.models import AccessChangeLog
from apps.accounts.models import CompanyMembership, User

from .admin_support import add_url, form_errors, post_change

pytestmark = pytest.mark.django_db(transaction=True)

MESSAGE = (
    "Another operation conflicted with this change. Nothing was saved. Please try again."
)


def database_error(sqlstate, kind=OperationalError):
    cause = Exception("driver error")
    cause.sqlstate = sqlstate
    error = kind("database error")
    error.__cause__ = cause
    return error


def fail_after_saving(monkeypatch, error):
    real, calls = access_admin.apply_steps, []

    def apply(*args):
        real(*args)
        calls.append(1)
        raise error

    monkeypatch.setattr(access_admin, "apply_steps", apply)
    return calls


def unchanged(member):
    member.refresh_from_db()
    assert (member.status, member.access_level) == ("active", "user")
    assert not AccessChangeLog.objects.exists() and not LogEntry.objects.exists()


def test_a_deadlock_after_the_writes_is_a_form_error_and_nothing_is_kept(
    world, op_client, monkeypatch
):
    calls = fail_after_saving(monkeypatch, database_error("40P01"))
    response = post_change(op_client, world["user"], status="removed", access_level="read_only")
    assert response.status_code == 200
    assert form_errors(response) == [MESSAGE]
    assert list(get_messages(response.wsgi_request)) == []
    assert calls == [1]
    unchanged(world["user"])


@pytest.mark.parametrize(
    "error",
    [
        database_error("55P03"), database_error("57014"), database_error(None),
        database_error("XX000", DatabaseError), OperationalError("deadlock detected"),
    ],
    ids=["55P03", "57014", "lost", "XX000", "no_cause"],
)
def test_other_errors_propagate(world, op_client, monkeypatch, error):
    calls = fail_after_saving(monkeypatch, error)
    with pytest.raises(type(error)) as raised:
        post_change(op_client, world["user"], access_level="read_only")
    assert raised.value is error and calls == [1]
    unchanged(world["user"])


def test_it_propagates_when_the_caller_owns_the_transaction(world, op_client, monkeypatch):
    error = database_error("40P01")
    fail_after_saving(monkeypatch, error)
    with pytest.raises(OperationalError) as raised, transaction.atomic():
        post_change(op_client, world["user"], access_level="read_only")
    assert raised.value is error
    unchanged(world["user"])


def test_a_deadlock_on_the_add_page_is_not_replayed(world, op_client, monkeypatch):
    calls = []

    def deadlock(*args, **kwargs):
        calls.append(1)
        raise database_error("40P01")

    monkeypatch.setattr(access_admin.CompanyMembershipAdmin, "log_addition", deadlock)
    user = User.objects.create_user(email="new@example.com", password="pw-12345!x")
    with pytest.raises(OperationalError):
        op_client.post(add_url(), {"company": str(world["c1"].pk), "user": str(user.pk)})
    assert calls == [1]
    assert not CompanyMembership.objects.filter(user=user).exists()
