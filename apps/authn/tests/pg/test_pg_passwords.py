"""
Password reset, change and model-level password saves on separate PostgreSQL connections.
Each race really overlaps: the first call is stopped while it holds its locks, and the test
waits until PostgreSQL itself (pg_blocking_pids) reports the second call blocked by it.
Lock order under test: USER row -> EMAIL TOKEN row -> OUTSTANDING (refresh) TOKEN rows.
"""

import pytest
from django.db import transaction
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.access.tests.pg.concurrency import evidence, sql
from apps.access.tests.pg.test_pg_retry import attempts_of
from apps.accounts.models import User
from apps.authn import jwt, services, sessions
from apps.authn.models import EmailToken
from apps.authn.tests.helpers import PASSWORD
from apps.common import retry, tokens

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

RESET = EmailToken.Purpose.PASSWORD_RESET
NEW, OTHER = "Another-strong-pass-42", "Third-strong-pass-77"


@pytest.fixture
def person(transactional_db):
    return User.objects.create_user(email="person@example.com", password=PASSWORD)


@pytest.fixture
def pair(person):
    return sessions.login("person@example.com", PASSWORD, "client")


def code(error):
    return None if error is None else error.code


def version(person):
    return User.objects.values_list("credentials_version", flat=True).get(pk=person.pk)


def live_refresh_tokens(person):
    return OutstandingToken.objects.filter(user=person, blacklistedtoken__isnull=True).count()


def paused(harness, fn, module, name, when="before"):
    """Run ``fn`` until ``module.name`` is called, and hold it there (its locks held)."""
    return harness.start_paused("first", fn, module, name, when=when)


def blocked(harness, holder, fn):
    waiter = harness.start("second", fn)
    harness.wait_blocked(waiter, holder)
    return waiter


def reset(raw, password=NEW):
    return lambda: services.reset_password(raw, password)


def refresh(raw):
    return lambda: sessions.refresh(raw)


def held_save(harness, fn):
    """Run ``fn`` in a transaction and pause after it, holding whatever it locked."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            result = fn()
            gate.pause()
        return result

    worker = harness.start("first", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def set_password(pk, raw):
    def run():
        user = User.objects.get(pk=pk)
        user.set_password(raw)
        user.save()

    return run


# --- reset against refresh ------------------------------------------------------------------------------


def test_a_refresh_waiting_for_a_reset_is_refused(harness, person, pair):
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, reset(token), sessions, "blacklist_outstanding")
    waiter = blocked(harness, holder, refresh(pair["refresh"]))
    gate.open()
    holder.result()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_invalid"
    assert version(person) == 1 and live_refresh_tokens(person) == 0
    evidence("refresh waiting for a reset: refused")


def test_a_reset_waiting_for_a_refresh_kills_the_new_pair_too(harness, person, pair):
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, refresh(pair["refresh"]), jwt, "new_pair")
    waiter = blocked(harness, holder, reset(token))
    gate.open()
    successor = holder.result()  # issued under the old version, before the reset
    waiter.result()
    assert live_refresh_tokens(person) == 0  # the reset blacklisted the successor as well
    with pytest.raises(sessions.SessionError):
        sessions.refresh(successor["refresh"])
    evidence("reset waiting for a refresh: no token survives")


# --- reset against reset and against a new link -----------------------------------------------------------


def test_two_resets_with_one_link_only_one_wins(harness, person):
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, reset(token, NEW), sessions, "blacklist_outstanding")
    waiter = blocked(harness, holder, reset(token, OTHER))
    gate.open()
    holder.result()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_used"
    assert User.objects.get(pk=person.pk).check_password(NEW) and version(person) == 1


def test_a_new_link_requested_during_a_reset_is_issued_after_it(harness, person):
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, reset(token), sessions, "blacklist_outstanding")
    waiter = blocked(harness, holder, lambda: services.issue_token(person, RESET))
    gate.open()
    holder.result()
    fresh = waiter.result()
    services.reset_password(fresh.token, OTHER)  # the newer link works
    assert User.objects.get(pk=person.pk).check_password(OTHER) and version(person) == 2


def test_a_reset_waiting_for_a_new_link_finds_its_link_retired(harness, person):
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, lambda: services.issue_token(person, RESET), tokens, "new_token")
    waiter = blocked(harness, holder, reset(token))
    gate.open()
    holder.result()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_used"
    assert User.objects.get(pk=person.pk).check_password(PASSWORD) and version(person) == 0


# --- change, admin-style saves, stale saves ----------------------------------------------------------------


def test_a_refresh_waiting_for_a_password_change_is_refused(harness, person, pair):
    holder, gate = paused(harness, lambda: services.change_password(person, PASSWORD, NEW), sessions, "blacklist_outstanding")
    waiter = blocked(harness, holder, refresh(pair["refresh"]))
    gate.open()
    fresh = holder.result()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_invalid"
    assert live_refresh_tokens(person) == 1 and sessions.refresh(fresh["refresh"])  # only the new pair lives


def test_a_refresh_waiting_for_an_admin_style_password_save_is_refused(harness, person, pair):
    holder, gate = held_save(harness, set_password(person.pk, NEW))  # e.g. the Django admin form
    waiter = blocked(harness, holder, refresh(pair["refresh"]))
    gate.open()
    holder.result()
    result, error = waiter.outcome()
    assert result is None and code(error) == "token_invalid" and version(person) == 1


def test_concurrent_password_changes_never_lose_an_increment(harness, person):
    holder, gate = held_save(harness, set_password(person.pk, NEW))
    waiter = blocked(harness, holder, set_password(person.pk, OTHER))
    gate.open()
    holder.result()
    waiter.result()
    assert version(person) == 2 and User.objects.get(pk=person.pk).check_password(OTHER)
    evidence("two overlapping password changes: +2")


def test_a_stale_profile_save_waiting_for_a_reset_cannot_undo_it(harness, person):
    stale = User.objects.get(pk=person.pk)  # loaded before the reset, as an admin form would
    token = services.issue_token(person, RESET).token
    holder, gate = paused(harness, reset(token), sessions, "blacklist_outstanding")

    def profile_edit():
        stale.first_name = "Edited"
        stale.save()

    waiter = blocked(harness, holder, profile_edit)  # waits for the reset's row lock
    gate.open()
    holder.result()
    waiter.result()
    fresh = User.objects.get(pk=person.pk)
    assert fresh.check_password(NEW) and fresh.credentials_version == 1 and fresh.first_name == "Edited"
    evidence("stale profile save after a reset: password and version kept")


# --- a real deadlock, retried -------------------------------------------------------------------------------


def rogue(harness, token_row_id, user_id):
    """Lock the email-token row, then the user row: the opposite of the services' order."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql("SELECT 1 FROM authn_emailtoken WHERE id = %s FOR UPDATE", [token_row_id])
            gate.pause()
            sql("SELECT 1 FROM accounts_user WHERE id = %s FOR UPDATE", [user_id])

    worker = harness.start("rogue", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def test_a_reset_is_retried_after_a_real_deadlock(harness, person, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)
    token = services.issue_token(person, RESET).token
    tries = attempts_of(harness, services, "consume_token")
    other, gate = rogue(harness, EmailToken.objects.get().pk, person.pk)
    service = harness.start("service", reset(token))
    harness.wait_blocked(service, by=other)
    gate.open()
    other.result()
    service.result()
    assert len(tries) == 2  # the first attempt was the deadlock victim, the second succeeded
    assert User.objects.get(pk=person.pk).check_password(NEW) and version(person) == 1
