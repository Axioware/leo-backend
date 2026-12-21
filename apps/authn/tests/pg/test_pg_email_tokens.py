"""
Email tokens on separate PostgreSQL connections. Each race makes the calls genuinely
overlap: the first is stopped while it holds the user row lock and the test waits
until PostgreSQL itself (pg_blocking_pids) reports the second blocked by it.
"""

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.access.tests.pg.concurrency import evidence, sql
from apps.access.tests.pg.test_pg_retry import attempts_of
from apps.accounts.models import User
from apps.authn import services
from apps.authn.exceptions import AuthError
from apps.authn.models import EmailToken
from apps.common import retry, tokens

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

VERIFY = EmailToken.Purpose.VERIFY_EMAIL
RESET = EmailToken.Purpose.PASSWORD_RESET


@pytest.fixture
def person(transactional_db):
    return User.objects.create_user(email="person@example.com", password="Sufficiently-long-9")


def issue(person, purpose=VERIFY):
    return lambda: services.issue_token(person, purpose)


def consume(raw, purpose=VERIFY):
    return lambda: services.consume_token(raw, purpose)


def race(harness, first, second, module, name, when):
    holder, gate = harness.start_paused("first", first, module, name, when=when)
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.outcome(), waiter.outcome()


def code(error):
    return None if error is None else error.code


def live(person, purpose=VERIFY):
    return EmailToken.objects.filter(user=person, purpose=purpose, used_at__isnull=True).count()


def test_two_issues_at_once_leave_exactly_one_live_token(harness, person):
    (first, _), (second, _) = race(harness, issue(person), issue(person), tokens, "new_token", "before")
    assert live(person) == 1 and EmailToken.objects.count() == 2
    # Issued in the order the lock was granted: the later one is the live one.
    assert code(_error(consume(first.token))) == "token_used"
    assert services.consume_token(second.token, VERIFY).pk == person.pk
    evidence("two overlapping issues: one live token")


def _error(call):
    try:
        call()
    except AuthError as exc:
        return exc
    return None


def test_two_consumers_of_one_token_only_one_wins(harness, person):
    issued = services.issue_token(person, VERIFY)
    (won, _), (lost, error) = race(
        harness, consume(issued.token), consume(issued.token), services, "_spend", "before"
    )
    assert won.pk == person.pk and lost is None and code(error) == "token_used"
    assert EmailToken.objects.get().used_at is not None
    evidence("two consumers: exactly one success")


def test_a_resend_waits_for_a_consume_and_the_new_link_stays_valid(harness, person):
    old = services.issue_token(person, VERIFY)
    (spent, _), (new, _) = race(harness, consume(old.token), issue(person), services, "_spend", "before")
    assert spent.pk == person.pk
    assert live(person) == 1
    assert services.consume_token(new.token, VERIFY).pk == person.pk


def test_a_consume_waits_for_a_resend_and_finds_the_old_link_dead(harness, person):
    old = services.issue_token(person, VERIFY)
    (new, _), (nothing, error) = race(
        harness, issue(person), consume(old.token), tokens, "new_token", "before"
    )
    assert nothing is None and code(error) == "token_used"
    assert services.consume_token(new.token, VERIFY).pk == person.pk


def test_different_people_do_not_block_each_other(harness, person):
    other = User.objects.create_user(email="other@example.com", password="Sufficiently-long-9")
    holder, gate = harness.start_paused("first", issue(person), tokens, "new_token", when="before")
    free = harness.start("second", issue(other))
    assert free.outcome()[0].token  # finishes while the first is still holding person's row
    gate.open()
    holder.outcome()


def test_the_database_enforces_one_live_token_and_the_purpose_list(person):
    services.issue_token(person, VERIFY)
    for digest, purpose in (("1" * 64, VERIFY), ("2" * 64, "bogus")):
        with pytest.raises(IntegrityError), transaction.atomic():
            EmailToken.objects.create(
                user=person, purpose=purpose, token_digest=digest, expires_at=timezone.now()
            )
    services.issue_token(person, RESET)  # another purpose is a different slot
    assert live(person) == 1 and live(person, RESET) == 1


# --- a real deadlock, retried ---------------------------------------------------------------


def rogue(harness, token_row_id, user_id):
    """Lock a token row, then the user row: the opposite of the services' order."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql("SELECT 1 FROM authn_emailtoken WHERE id = %s FOR UPDATE", [token_row_id])
            gate.pause()
            sql("SELECT 1 FROM accounts_user WHERE id = %s FOR UPDATE", [user_id])

    worker = harness.start("rogue", run)
    harness.wait_reached(gate, worker)
    return worker, gate


@pytest.mark.parametrize("which", ["issue", "consume"])
def test_issue_and_consume_are_retried_after_a_real_deadlock(harness, person, monkeypatch, which):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)
    current = services.issue_token(person, VERIFY)
    tries = attempts_of(harness, services, "_purpose")
    other, gate = rogue(harness, EmailToken.objects.get().pk, person.pk)
    call = issue(person) if which == "issue" else consume(current.token)
    service = harness.start("service", call)
    harness.wait_blocked(service, by=other)
    gate.open()
    other.result()
    result = service.result()
    assert len(tries) == 2  # the first attempt was the deadlock victim
    if which == "issue":
        assert live(person) == 1 and services.consume_token(result.token, VERIFY)
    else:
        assert result.pk == person.pk and EmailToken.objects.get().used_at is not None
    evidence(f"{which} retried after a real deadlock")
