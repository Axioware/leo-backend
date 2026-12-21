"""
Stage 10 Step 8 (H1) on separate PostgreSQL connections: the emailed link, send-link and
acceptance overlapping for real. As in test_pg_invitations, the first call is stopped while it
holds its locks and the test waits until PostgreSQL (pg_blocking_pids) reports the second
blocked by it. Nothing relies on sleeping.
"""

import re

import pytest
from django.core import mail
from django.db import IntegrityError, transaction

from apps.access.actors import Actor
from apps.access.tests.pg.concurrency import evidence
from apps.access.tests.pg.test_pg_retry import attempts_of, deadlocked
from apps.accounts.models import CompanyMembership, User
from apps.authn import services as authn_services
from apps.authn import sessions
from apps.common import retry
from apps.invitations import services, tokens
from apps.invitations.models import Invitation
from apps.invitations.tests.helpers import emailed

from .test_pg_invitations import code, invite, people, race, raw_invitation

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

PASSWORD = "Sufficiently-long-9x"


def accept(token, **kwargs):
    return lambda: services.accept_invitation(token, **kwargs)


def accept_new(token):
    return accept(token, password=PASSWORD)


def send_link(token):
    return lambda: services.send_invitation_link(token)


def mailed_tokens():
    return [re.search(r"token=([A-Za-z0-9_-]+)", m.body).group(1) for m in mail.outbox]


def digest_now(result):
    return Invitation.objects.get(pk=result.invitation.pk).email_token_digest


# --- send-link against acceptance -----------------------------------------------------------------------


def test_an_acceptance_with_the_emailed_link_loses_to_a_send_link_that_replaced_it(harness, ivt):
    result = invite(ivt)
    old = emailed(result)
    mail.outbox.clear()
    (_, error_first), (_, error) = race(
        harness, send_link(result.token), accept_new(old), services, "_email_after_commit", "before"
    )
    assert error_first is None
    assert code(error) == "invitation_not_found"  # re-checked under the lock: the old emailed link is dead
    assert people() == (0, 0)
    (fresh,) = mailed_tokens()
    assert tokens.digest(fresh) == digest_now(result)
    assert accept_new(fresh)().status == "active"


def test_a_send_link_after_an_acceptance_sends_nothing(harness, ivt):
    result = invite(ivt)
    mailed = emailed(result)
    before = digest_now(result)
    mail.outbox.clear()
    (membership, _), (sent, error) = race(
        harness, accept_new(mailed), send_link(result.token), services, "set_membership_status", "before"
    )
    assert membership.status == "active" and error is None and sent is None
    assert mail.outbox == []
    assert digest_now(result) == before
    assert Invitation.objects.get(pk=result.invitation.pk).state == "accepted"


# --- send-link against resend, revoke and itself -------------------------------------------------------------


def test_a_send_link_with_a_copy_link_a_resend_replaced_sends_nothing(harness, ivt):
    result = invite(ivt)
    resend = lambda: services.resend_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk)
    mail.outbox.clear()
    (fresh, _), (_, error) = race(harness, resend, send_link(result.token), services, "_locked_invitation", "after")
    assert error is None
    assert len(mail.outbox) == 1  # only the resend's email
    (resent,) = mailed_tokens()
    assert tokens.digest(resent) == digest_now(result)
    assert fresh.token not in mail.outbox[0].body


def test_a_send_link_waits_for_a_revoke_and_sends_nothing(harness, ivt):
    result = invite(ivt)
    revoke = lambda: services.revoke_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk)
    before = digest_now(result)
    mail.outbox.clear()
    (revoked, _), (_, error) = race(harness, revoke, send_link(result.token), services, "_locked_invitation", "after")
    assert revoked.state == "revoked" and error is None
    assert mail.outbox == [] and digest_now(result) == before


def test_two_send_links_leave_exactly_one_live_emailed_link(harness, ivt):
    result = invite(ivt)
    mail.outbox.clear()
    (_, first_error), (_, second_error) = race(
        harness, send_link(result.token), send_link(result.token), services, "_email_after_commit", "before"
    )
    assert first_error is None and second_error is None
    sent = mailed_tokens()
    assert len(sent) == 2 and len(set(sent)) == 2
    live = [t for t in sent if tokens.digest(t) == digest_now(result)]
    assert len(live) == 1  # the earlier one died when the later replaced it
    dead = next(t for t in sent if t not in live)
    assert code(_error_of(accept_new(dead))) == "invitation_not_found"
    assert accept_new(live[0])().status == "active"


def _error_of(call):
    try:
        call()
    except Exception as exc:  # noqa: BLE001
        return exc
    return None


# --- two acceptances, emailed link ---------------------------------------------------------------------------


def test_two_acceptances_with_the_emailed_link_create_one_account(harness, ivt):
    result = invite(ivt)
    mailed = emailed(result)
    (won, _), (lost, error) = race(
        harness, accept_new(mailed), accept(mailed, password=PASSWORD, first_name="Second"),
        services, "set_membership_status", "before",
    )
    assert won is not None and lost is None and code(error) == "invitation_used"
    assert people() == (1, 1)
    assert User.objects.get(email="newbie@example.com").email_verified_at is not None


# --- the verification write against the account's own locks ----------------------------------------------------


def existing_account(email="known@example.com"):
    return User.objects.create_user(email=email, password=PASSWORD)


def test_an_emailed_acceptance_waits_for_a_password_change_and_both_hold(harness, ivt):
    """change_password holds the user row; the acceptance (company lock held) waits for it. No cycle."""
    user = existing_account()
    result = invite(ivt, email=user.email)
    mailed = emailed(result)
    change = lambda: authn_services.change_password(User.objects.get(pk=user.pk), PASSWORD, "Another-long-pass-7")
    (pair, change_error), (membership, error) = race(
        harness, change, accept(mailed, user=User.objects.get(pk=user.pk)),
        sessions, "blacklist_outstanding", "before",
    )
    assert change_error is None and error is None
    assert membership.status == "active"
    fresh = User.objects.get(pk=user.pk)
    assert fresh.check_password("Another-long-pass-7") and fresh.email_verified_at is not None
    assert fresh.credentials_version == user.credentials_version + 1


def test_a_password_change_waits_for_an_emailed_acceptance_and_both_hold(harness, ivt):
    user = existing_account()
    result = invite(ivt, email=user.email)
    mailed = emailed(result)
    change = lambda: authn_services.change_password(User.objects.get(pk=user.pk), PASSWORD, "Another-long-pass-7")
    # Held right after the verification UPDATE: the acceptance has the user row locked.
    (membership, error), (_, change_error) = race(
        harness, accept(mailed, user=User.objects.get(pk=user.pk)), change,
        services, "_record_email_verified", "after",
    )
    assert error is None and change_error is None
    fresh = User.objects.get(pk=user.pk)
    assert fresh.check_password("Another-long-pass-7") and fresh.email_verified_at is not None
    assert CompanyMembership.objects.get(pk=membership.pk).status == "active"
    evidence("emailed acceptance and password change overlap without deadlock, both orders")


# --- the database -----------------------------------------------------------------------------------------------


def test_the_database_keeps_emailed_digests_unique_and_allows_many_nulls(ivt):
    raw_invitation(ivt, email="a@example.com", token_digest="a" * 64, email_token_digest="e" * 64)
    with pytest.raises(IntegrityError):
        raw_invitation(ivt, email="b@example.com", token_digest="b" * 64, email_token_digest="e" * 64)
    raw_invitation(ivt, email="c@example.com", token_digest="c" * 64, email_token_digest=None)
    raw_invitation(ivt, email="d@example.com", token_digest="d" * 64, email_token_digest=None)
    assert Invitation.objects.filter(email_token_digest__isnull=True).count() == 2


def test_the_emailed_digest_column_is_what_the_migration_says(ivt):
    from apps.access.tests.pg.concurrency import sql

    rows = sql(
        "SELECT data_type, character_maximum_length, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'invitations_invitation' AND column_name = 'email_token_digest'"
    )
    assert rows == [("character varying", 64, "YES")]


# --- a real deadlock, retried -------------------------------------------------------------------------------------


@pytest.fixture
def retrying(monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)


def test_send_link_is_retried_after_a_real_deadlock_and_emails_once(harness, ivt, retrying):
    result = invite(ivt, "inviter", "r@example.com")
    mail.outbox.clear()
    tries = attempts_of(harness, services, "_lock_company")
    other, service, _ = deadlocked(
        harness, ivt, send_link(result.token), held_row=("invitations_invitation", result.invitation.pk)
    )
    other.result()
    service.result()
    assert len(tries) == 2  # the first attempt was the deadlock victim
    (fresh,) = mailed_tokens()  # the victim's attempt was rolled back and sent nothing
    assert tokens.digest(fresh) == digest_now(result)
    evidence("send-link retried after a real deadlock")


def test_emailed_acceptance_is_retried_after_a_real_deadlock(harness, ivt, retrying):
    result = invite(ivt, "inviter", "again@example.com")
    mailed = emailed(result)
    tries = attempts_of(harness, services, "_lock_company")
    other, service, _ = deadlocked(
        harness, ivt, accept_new(mailed), held_row=("invitations_invitation", result.invitation.pk)
    )
    other.result()
    membership = service.result()
    assert len(tries) == 2 and membership.status == "active"
    assert people("again@example.com") == (1, 1)
    assert User.objects.get(email="again@example.com").email_verified_at is not None


def test_a_copy_link_never_creates_an_account_even_under_overlap(harness, ivt):
    """Two copy-link attempts overlapping a send-link: none creates an account."""
    result = invite(ivt)
    (_, _), (_, error) = race(
        harness, send_link(result.token), accept_new(result.token), services, "_email_after_commit", "before"
    )
    assert code(error) == "email_confirmation_required"
    assert people() == (0, 0)
    with transaction.atomic():
        assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"
