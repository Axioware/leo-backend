from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.authn import services
from apps.authn.exceptions import AuthError
from apps.authn.models import EmailToken
from apps.common import tokens

pytestmark = pytest.mark.django_db

VERIFY, RESET = EmailToken.Purpose.VERIFY_EMAIL, EmailToken.Purpose.PASSWORD_RESET


def code_of(call):
    try:
        call()
    except AuthError as exc:
        return exc.code
    raise AssertionError("expected a refusal")


def test_issue_then_consume_returns_the_user(person):
    issued = services.issue_token(person, VERIFY)
    assert services.consume_token(issued.token, VERIFY).pk == person.pk


def test_only_the_digest_is_stored_and_the_raw_token_is_not_in_the_repr(person):
    issued = services.issue_token(person, VERIFY)
    row = EmailToken.objects.get()
    assert row.token_digest == tokens.digest(issued.token) != issued.token
    assert issued.token not in repr(issued) and issued.token not in str(list(EmailToken.objects.values()))


def test_a_token_works_once(person):
    issued = services.issue_token(person, RESET)
    services.consume_token(issued.token, RESET)
    assert code_of(lambda: services.consume_token(issued.token, RESET)) == "token_used"


def test_lifetimes_are_24_hours_for_verification_and_30_minutes_for_reset(person):
    now = timezone.now()
    verify = services.issue_token(person, VERIFY)
    reset = services.issue_token(person, RESET)
    assert abs(verify.expires_at - (now + timedelta(hours=24))) < timedelta(seconds=30)
    assert abs(reset.expires_at - (now + timedelta(minutes=30))) < timedelta(seconds=30)


@pytest.mark.parametrize(
    "offset, outcome",
    [(timedelta(microseconds=-1), "ok"), (timedelta(0), "token_expired"), (timedelta(microseconds=1), "token_expired")],
    ids=["1us-before", "at-expiry", "1us-after"],
)
def test_expiry_boundary_with_frozen_time(person, monkeypatch, offset, outcome):
    """Now = expires_at + offset. A token is good strictly before its expiry instant."""
    issued = services.issue_token(person, VERIFY)
    expires_at = EmailToken.objects.get().expires_at
    monkeypatch.setattr(services, "timezone", SimpleNamespace(now=lambda: expires_at + offset))
    if outcome == "ok":
        assert services.consume_token(issued.token, VERIFY).pk == person.pk
        assert EmailToken.objects.get().used_at == expires_at + offset
    else:
        assert code_of(lambda: services.consume_token(issued.token, VERIFY)) == outcome
        assert EmailToken.objects.get().used_at is None  # a failed try spends nothing


def test_a_token_is_only_good_for_its_purpose(person):
    issued = services.issue_token(person, VERIFY)
    assert code_of(lambda: services.consume_token(issued.token, RESET)) == "invalid_token"
    assert services.consume_token(issued.token, VERIFY)  # and it was not spent by the failed try


def test_a_new_token_retires_the_old_one_of_the_same_purpose_only(person):
    old_verify = services.issue_token(person, VERIFY)
    reset = services.issue_token(person, RESET)
    new_verify = services.issue_token(person, VERIFY)
    assert code_of(lambda: services.consume_token(old_verify.token, VERIFY)) == "token_used"
    assert services.consume_token(new_verify.token, VERIFY)
    assert services.consume_token(reset.token, RESET)  # the other purpose was not touched
    assert EmailToken.objects.filter(user=person, purpose=VERIFY, used_at__isnull=True).count() == 0


@pytest.mark.parametrize("raw", ["", "nope", "é" * 43, "a" * 129, None, 123])
def test_unknown_or_malformed_tokens_are_invalid(person, raw):
    services.issue_token(person, VERIFY)
    assert code_of(lambda: services.consume_token(raw, VERIFY)) == "invalid_token"


def test_inactive_accounts_get_no_token(person):
    User.objects.filter(pk=person.pk).update(is_active=False)
    assert code_of(lambda: services.issue_token(person, VERIFY)) == "account_inactive"
    assert EmailToken.objects.count() == 0


def test_an_unknown_purpose_is_a_programming_error(person):
    with pytest.raises(ValueError):
        services.issue_token(person, "something_else")


def test_a_caller_failure_after_consume_does_not_spend_the_token(person):
    issued = services.issue_token(person, VERIFY)
    with pytest.raises(RuntimeError), transaction.atomic():
        services.consume_token(issued.token, VERIFY)
        raise RuntimeError("the caller failed afterwards")
    assert services.consume_token(issued.token, VERIFY)


def test_the_database_allows_one_live_token_per_user_and_purpose(person):
    services.issue_token(person, VERIFY)
    with pytest.raises(IntegrityError), transaction.atomic():
        EmailToken.objects.create(
            user=person, purpose=VERIFY, token_digest="f" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        EmailToken.objects.create(
            user=person, purpose="bogus", token_digest="e" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )


def test_tokens_of_two_people_do_not_interfere(person):
    other = User.objects.create_user(email="other@example.com", password="Sufficiently-long-9")
    a, b = services.issue_token(person, VERIFY), services.issue_token(other, VERIFY)
    assert services.consume_token(a.token, VERIFY).pk == person.pk
    assert services.consume_token(b.token, VERIFY).pk == other.pk


@pytest.mark.parametrize("purpose", [VERIFY, RESET])
def test_consume_refuses_an_account_deactivated_after_issue(person, purpose):
    issued = services.issue_token(person, purpose)
    User.objects.filter(pk=person.pk).update(is_active=False)
    assert code_of(lambda: services.consume_token(issued.token, purpose)) == "account_inactive"
    assert EmailToken.objects.get().used_at is None  # not spent: reactivation makes the link usable again
    User.objects.filter(pk=person.pk).update(is_active=True)
    assert services.consume_token(issued.token, purpose).pk == person.pk
