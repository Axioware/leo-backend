"""
Refresh, logout and session revocation on separate PostgreSQL connections. Each race stops the
first call after it holds its locks (inside ``jwt.new_pair`` for refresh) and waits until
PostgreSQL itself (pg_blocking_pids) reports the second call blocked by it.
"""

import pytest
from django.db import transaction
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.access.tests.pg.concurrency import evidence, sql
from apps.access.tests.pg.test_pg_retry import attempts_of
from apps.accounts.models import User
from apps.authn import jwt, sessions
from apps.authn.tests.helpers import PASSWORD, now
from apps.common import retry

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def person(transactional_db):
    return User.objects.create_user(email="person@example.com", password=PASSWORD)


@pytest.fixture
def pair(person):
    return sessions.login("person@example.com", PASSWORD, "client")


def race(harness, first, second):
    holder, gate = harness.start_paused("first", first, jwt, "new_pair", when="before")
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.outcome(), waiter.outcome()


def refresh(raw):
    return lambda: sessions.refresh(raw)


def code(error):
    return None if error is None else error.code


def outstanding_live(person):
    return OutstandingToken.objects.filter(user=person, blacklistedtoken__isnull=True).count()


def test_two_refreshes_of_one_token_give_exactly_one_successor(harness, person, pair):
    (won, _), (lost, error) = race(harness, refresh(pair["refresh"]), refresh(pair["refresh"]))
    assert won["refresh"] and lost is None and code(error) == "token_invalid"
    assert outstanding_live(person) == 1 and BlacklistedToken.objects.count() == 1
    evidence("two refreshes of one token: one successor")


def test_refresh_then_logout_of_the_old_token_leaves_the_successor_usable(harness, person, pair):
    (won, _), (_, error) = race(harness, refresh(pair["refresh"]), lambda: sessions.logout(pair["refresh"]))
    assert error is None and outstanding_live(person) == 1
    assert sessions.refresh(won["refresh"])["refresh"]


def test_logout_then_refresh_refuses_the_refresh(harness, person, pair):
    holder, gate = harness.start_paused("first", lambda: sessions.logout(pair["refresh"]), sessions, "_blacklist", when="before")
    waiter = harness.start("second", refresh(pair["refresh"]))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.outcome()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_invalid"
    assert outstanding_live(person) == 0


def test_refresh_against_a_version_bump_leaves_no_usable_session(harness, person, pair):
    (won, _), (version, _err) = race(harness, refresh(pair["refresh"]), lambda: sessions.revoke_all_sessions(person))
    assert version == 1 and outstanding_live(person) == 0, (version, _err)
    # The successor was issued before the bump and is now refused too.
    with pytest.raises(sessions.SessionError):
        sessions.refresh(won["refresh"])


def test_a_version_bump_then_refresh_refuses_the_refresh(harness, person, pair):
    holder, gate = harness.start_paused(
        "first", lambda: sessions.revoke_all_sessions(person), sessions, "blacklist_outstanding", when="before"
    )
    waiter = harness.start("second", refresh(pair["refresh"]))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.outcome()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_invalid" and outstanding_live(person) == 0


def test_refresh_against_deactivation_leaves_no_successor_working(harness, person, pair):
    def deactivate():
        with transaction.atomic():
            User.objects.select_for_update().get(pk=person.pk)
            User.objects.filter(pk=person.pk).update(is_active=False)

    (won, _), (_, _) = race(harness, refresh(pair["refresh"]), deactivate)
    with pytest.raises(sessions.SessionError):
        sessions.refresh(won["refresh"])  # the account is inactive now


def test_many_parallel_logins_are_independent_sessions(harness, person):
    workers = [harness.start(f"login{i}", lambda i=i: sessions.login("person@example.com", PASSWORD, f"c{i}")) for i in range(6)]
    results = [w.outcome()[0] for w in workers]
    assert len({r["refresh"] for r in results}) == 6 and outstanding_live(person) == 6
    for result in results:
        assert sessions.refresh(result["refresh"])["refresh"]


def rogue(harness, outstanding_id, user_id):
    """Lock a token row, then the user row: the opposite of the services' order."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql("SELECT 1 FROM token_blacklist_outstandingtoken WHERE id = %s FOR UPDATE", [outstanding_id])
            gate.pause()
            sql("SELECT 1 FROM accounts_user WHERE id = %s FOR UPDATE", [user_id])

    worker = harness.start("rogue", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def test_refresh_is_retried_after_a_real_deadlock(harness, person, pair, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)
    tries = attempts_of(harness, sessions, "_uuid")
    other, gate = rogue(harness, OutstandingToken.objects.get().pk, person.pk)
    service = harness.start("service", refresh(pair["refresh"]))
    harness.wait_blocked(service, by=other)
    gate.open()
    other.result()
    result = service.result()
    assert len(tries) == 2 and result["refresh"]
    assert outstanding_live(person) == 1 and BlacklistedToken.objects.count() == 1
