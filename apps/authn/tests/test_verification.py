import logging
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.authn import services
from apps.authn.models import EmailToken
from apps.common import tokens

pytestmark = pytest.mark.django_db

VERIFY, RESET = EmailToken.Purpose.VERIFY_EMAIL, EmailToken.Purpose.PASSWORD_RESET


def post(name, **data):
    return APIClient().post(reverse(name), data, format="json")


def body(response):
    return response.json()


def link_token(message):
    return message.body.split("token=")[1].split()[0]


# --- verify-email --------------------------------------------------------------------------------


def test_following_the_link_verifies_the_address(person):
    issued = services.issue_token(person, VERIFY)
    response = post("auth-verify-email", token=issued.token)
    assert response.status_code == 200 and body(response) == {"email_verified": True}
    assert response["Cache-Control"] == "no-store"
    person.refresh_from_db()
    assert person.email_verified_at is not None


def test_a_link_works_once(person):
    issued = services.issue_token(person, VERIFY)
    assert post("auth-verify-email", token=issued.token).status_code == 200
    again = post("auth-verify-email", token=issued.token)
    assert again.status_code == 410 and body(again)["code"] == "token_used"


def test_an_expired_link_is_gone_and_verifies_nothing(person):
    issued = services.issue_token(person, VERIFY)
    EmailToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = post("auth-verify-email", token=issued.token)
    assert response.status_code == 410 and body(response)["code"] == "token_expired"
    person.refresh_from_db()
    assert person.email_verified_at is None


@pytest.mark.parametrize("token", ["", "nope", "é" * 43, "a" * 129, "a" * 43])
def test_unknown_or_malformed_links_are_400(person, token):
    response = post("auth-verify-email", token=token)
    assert response.status_code == 400
    assert body(response).get("code", "invalid_token") == "invalid_token" or "token" in body(response)


def test_a_password_reset_link_cannot_verify_an_address(person):
    reset = services.issue_token(person, RESET)
    response = post("auth-verify-email", token=reset.token)
    assert response.status_code == 400 and body(response)["code"] == "invalid_token"
    person.refresh_from_db()
    assert person.email_verified_at is None


def test_a_deactivated_account_is_not_verified(person):
    issued = services.issue_token(person, VERIFY)
    User.objects.filter(pk=person.pk).update(is_active=False)
    response = post("auth-verify-email", token=issued.token)
    assert response.status_code == 403 and body(response)["code"] == "account_inactive"
    assert User.objects.get(pk=person.pk).email_verified_at is None


def test_verifying_an_already_verified_address_keeps_the_first_timestamp(person):
    first = services.issue_token(person, VERIFY)
    services.verify_email(first.token)
    stamp = User.objects.get(pk=person.pk).email_verified_at
    second = services.issue_token(person, VERIFY)
    assert post("auth-verify-email", token=second.token).status_code == 200
    assert User.objects.get(pk=person.pk).email_verified_at == stamp


def test_a_stale_authorization_header_does_not_break_the_public_call(person):
    issued = services.issue_token(person, VERIFY)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer not-a-jwt")
    assert client.post(reverse("auth-verify-email"), {"token": issued.token}, format="json").status_code == 200


def test_the_verify_endpoint_is_throttled_per_client(person):
    for _ in range(10):
        post("auth-verify-email", token="nope")
    assert post("auth-verify-email", token="nope").status_code == 429


# --- resend-verification: the same answer for everyone -------------------------------------------------


@pytest.fixture
def accounts(db):
    return {
        "unverified": User.objects.create_user(email="unverified@example.com", password="Sufficiently-long-9"),
        "verified": User.objects.create_user(
            email="verified@example.com", password="Sufficiently-long-9", email_verified_at=timezone.now()),
        "inactive": User.objects.create_user(
            email="inactive@example.com", password="Sufficiently-long-9", is_active=False),
    }


def test_every_address_gets_the_identical_response(accounts, sent):
    answers = []
    for address in ("unverified@example.com", "verified@example.com", "inactive@example.com", "nobody@example.com"):
        with sent():
            response = post("auth-resend-verification", email=address)
        answers.append((response.status_code, response.json(), response["Cache-Control"]))
    assert len(set(map(repr, answers))) == 1
    assert answers[0][0] == 202 and answers[0][1] == {"detail": services.GENERIC_RESPONSE}


def test_only_an_active_unverified_account_gets_an_email(accounts, sent):
    for address in ("verified@example.com", "inactive@example.com", "nobody@example.com"):
        with sent():
            post("auth-resend-verification", email=address)
    assert mail.outbox == []
    with sent():
        post("auth-resend-verification", email=" Unverified@Example.com ")
    assert [m.to for m in mail.outbox] == [["unverified@example.com"]]


def test_the_emailed_link_verifies_and_the_token_is_in_no_response(accounts, sent):
    with sent():
        response = post("auth-resend-verification", email="unverified@example.com")
    token = link_token(mail.outbox[0])
    assert token not in response.content.decode() and tokens.digest(token) not in response.content.decode()
    assert post("auth-verify-email", token=token).status_code == 200
    assert User.objects.get(email="unverified@example.com").email_verified_at is not None


def test_a_resend_kills_the_previous_link(accounts, sent):
    with sent():
        post("auth-resend-verification", email="unverified@example.com")
    with sent():
        post("auth-resend-verification", email="unverified@example.com")
    old, new = link_token(mail.outbox[0]), link_token(mail.outbox[1])
    assert post("auth-verify-email", token=old).json()["code"] == "token_used"
    assert post("auth-verify-email", token=new).status_code == 200


def test_one_address_gets_at_most_three_emails_an_hour_and_nobody_can_tell(accounts, sent):
    answers = set()
    for _ in range(5):
        with sent():
            response = post("auth-resend-verification", email="unverified@example.com")
        answers.add((response.status_code, repr(response.json())))
    assert len(mail.outbox) == 3 and len(answers) == 1


def test_the_client_is_throttled_across_addresses(accounts):
    for n in range(5):
        assert post("auth-resend-verification", email=f"x{n}@example.com").status_code == 202
    assert post("auth-resend-verification", email="x6@example.com").status_code == 429


def test_a_malformed_address_is_a_plain_400(accounts):
    assert post("auth-resend-verification", email="not-an-email").status_code == 400
    assert post("auth-resend-verification").status_code == 400


def test_a_mail_failure_is_logged_without_address_or_token_and_changes_nothing_else(accounts, sent, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise OSError("refused recipient unverified@example.com")

    monkeypatch.setattr(services, "send_mail", boom)
    with caplog.at_level(logging.ERROR), sent():
        response = post("auth-resend-verification", email="unverified@example.com")
    assert response.status_code == 202
    assert "OSError" in caplog.text and "unverified@example.com" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert EmailToken.objects.filter(used_at__isnull=True).count() == 1  # a link exists; a retry mails a new one


# --- verification is not login, and invitations do not verify -----------------------------------------


def test_an_unverified_account_still_authenticates(accounts):
    from django.contrib.auth import authenticate

    user = authenticate(username="unverified@example.com", password="Sufficiently-long-9")
    assert user is not None and user.email_verified_at is None


def test_accepting_through_the_copy_link_never_verifies(ivt, sent):
    """The copy link was in the inviter's hands: it proves nothing about the mailbox (Step 8, H1)."""
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services

    existing = User.objects.create_user(email="existing.person@example.com", password="Sufficiently-long-9")
    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, existing.email)
    with sent():
        membership = invitation_services.accept_invitation(result.token, user=existing)
    assert membership.status == "active"
    assert User.objects.get(pk=existing.pk).email_verified_at is None


def test_accepting_through_the_emailed_link_verifies_the_new_account(ivt, sent):
    """D2: holding the emailed link proves the mailbox, like a verification link."""
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services
    from apps.invitations.tests.helpers import emailed

    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, "new.person@example.com")
    with sent():
        membership = invitation_services.accept_invitation(emailed(result), password="Sufficiently-long-9")
    assert membership.status == "active"
    assert User.objects.get(email="new.person@example.com").email_verified_at is not None


def test_accepting_through_the_emailed_link_verifies_a_signed_in_account(ivt, sent):
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services
    from apps.invitations.tests.helpers import emailed

    existing = User.objects.create_user(email="existing.person@example.com", password="Sufficiently-long-9")
    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, existing.email)
    with sent():
        invitation_services.accept_invitation(emailed(result), user=existing)
    assert User.objects.get(pk=existing.pk).email_verified_at is not None


def test_an_earlier_verification_is_kept(ivt, sent):
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services
    from apps.invitations.tests.helpers import emailed

    when = timezone.now() - timedelta(days=30)
    existing = User.objects.create_user(email="existing.person@example.com", password="Sufficiently-long-9")
    User.objects.filter(pk=existing.pk).update(email_verified_at=when)
    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, existing.email)
    with sent():
        invitation_services.accept_invitation(emailed(result), user=User.objects.get(pk=existing.pk))
    assert User.objects.get(pk=existing.pk).email_verified_at == when
