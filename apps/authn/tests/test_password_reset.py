import logging
from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail
from django.utils import timezone
from django.urls import reverse
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.accounts.models import User
from apps.authn import services
from apps.authn.models import EmailToken

from .helpers import PASSWORD, bearer, fresh_ip, login, post, tokens_for

pytestmark = pytest.mark.django_db

RESET = EmailToken.Purpose.PASSWORD_RESET
NEW = "Another-strong-pass-42"


@pytest.fixture
def people(db):
    return {
        "user": User.objects.create_user(email="user@example.com", password=PASSWORD),
        "inactive": User.objects.create_user(email="inactive@example.com", password=PASSWORD, is_active=False),
        "nopass": User.objects.create_user(email="nopass@example.com", password=None),
    }


ANY_API = reverse("invitation-list", kwargs={"company_id": "00000000-0000-0000-0000-000000000001"})


def forgot(email, ip=None):
    return post("auth-password-forgot", {"email": email}, ip=ip)


def reset(token, password=NEW, ip=None):
    return post("auth-password-reset", {"token": token, "password": password}, ip=ip)


def link_token(message):
    return message.body.split("token=")[1].split()[0]


def issue(user):
    return services.issue_token(user, RESET).token


# --- forgot ------------------------------------------------------------------------------------------


def test_every_address_gets_the_same_answer_and_only_a_real_account_gets_mail(people, sent):
    answers = []
    for email in ("user@example.com", "nobody@example.com", "inactive@example.com"):
        with sent():
            response = forgot(email)
        answers.append((response.status_code, response.json(), response["Cache-Control"]))
    assert len(set(map(str, answers))) == 1 and answers[0][0] == 202
    assert answers[0][1] == {"detail": services.PASSWORD_RESET_GENERIC}
    assert [m.to for m in mail.outbox] == [["user@example.com"]]
    message = mail.outbox[0]
    assert message.body.count("http://localhost:3000/reset-password?token=") == 1 and "30 minutes" in message.body


def test_an_account_without_a_usable_password_can_set_one(people, sent):
    with sent():
        forgot("nopass@example.com")
    with sent():
        assert reset(link_token(mail.outbox[0])).status_code == 200
    assert login("nopass@example.com", NEW).status_code == 200


def test_the_address_is_normalized(people, sent):
    with sent():
        forgot("  USER@Example.COM ")
    assert [m.to for m in mail.outbox] == [["user@example.com"]]


def test_a_new_request_retires_the_previous_link(people, sent):
    with sent():
        forgot("user@example.com")
        forgot("user@example.com")
    first, second = (link_token(m) for m in mail.outbox)
    assert reset(first).json()["code"] == "token_used"
    with sent():
        assert reset(second).status_code == 200


def test_three_emails_per_address_per_hour_then_silence(people, sent):
    for _ in range(5):
        with sent():
            assert forgot("user@example.com").status_code == 202  # fresh client each time
    assert len(mail.outbox) == 3


def test_forgot_is_throttled_per_client(people):
    ip = fresh_ip()
    for _ in range(5):
        assert forgot("nobody@example.com", ip=ip).status_code == 202
    assert forgot("nobody@example.com", ip=ip).status_code == 429


def test_a_malformed_address_is_a_plain_400(people):
    assert forgot("not-an-address").status_code == 400


def test_a_mail_failure_is_logged_without_the_address_or_token(people, sent, caplog):
    with caplog.at_level(logging.ERROR, logger="apps.authn"), mock.patch(
        "apps.authn.services.send_mail", side_effect=OSError("550 user@example.com rejected")
    ):
        with sent():
            assert forgot("user@example.com").status_code == 202
    assert "could not send a password reset email (OSError)" in caplog.text
    assert "user@example.com" not in caplog.text and EmailToken.objects.count() == 1


# --- reset -----------------------------------------------------------------------------------------------


def test_a_reset_sets_the_password_and_ends_every_session(people, sent):
    user = people["user"]
    one, two = tokens_for("user@example.com"), tokens_for("user@example.com")
    token = issue(user)
    with sent():
        response = reset(token)
    assert response.status_code == 200 and response.json() == {"password_reset": True}
    assert "access" not in response.json() and response["Cache-Control"] == "no-store"  # no sign-in
    # Both earlier refresh tokens were blacklisted by the reset itself, and it issued none.
    assert OutstandingToken.objects.filter(user=user).count() == 2
    assert not OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True).exists()
    assert login("user@example.com", PASSWORD).status_code == 401
    assert login("user@example.com", NEW).status_code == 200
    for pair in (one, two):
        assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401
        assert bearer(pair["access"]).get(ANY_API).json()["code"] == "token_revoked"
    user.refresh_from_db()
    assert user.credentials_version == 1


def test_a_reset_records_the_address_as_verified_once(people, sent):
    user = people["user"]
    with sent():
        reset(issue(user))
    user.refresh_from_db()
    first = user.email_verified_at
    assert first is not None
    with sent():
        reset(issue(user), "Third-strong-pass-77")
    user.refresh_from_db()
    assert user.email_verified_at == first  # set only when it was empty


def test_a_reset_clears_the_failed_logins_of_the_address(people, sent):
    for _ in range(20):
        login("user@example.com", "wrong-password-x")  # 20 clients: the address is locked everywhere
    assert login("user@example.com").status_code == 429
    with sent():
        reset(issue(people["user"]))
    assert login("user@example.com", NEW).status_code == 200


def test_a_reset_clears_the_resetting_clients_own_count(people, sent):
    ip = fresh_ip()
    for _ in range(5):
        login("user@example.com", "wrong-password-x", ip=ip)
    assert login("user@example.com", NEW, ip=ip).status_code == 429
    with sent():
        reset(issue(people["user"]), ip=ip)
    assert login("user@example.com", NEW, ip=ip).status_code == 200


def test_the_owner_is_told_after_the_change(people, sent):
    with sent():
        reset(issue(people["user"]))
    assert [m.subject for m in mail.outbox] == ["Your LEO CRM password was changed"]
    assert NEW not in mail.outbox[0].body and "token" not in mail.outbox[0].body


def test_a_notification_failure_keeps_the_new_password_and_the_revocation(people, sent, caplog):
    pair = tokens_for("user@example.com")
    with caplog.at_level(logging.ERROR, logger="apps.authn"), mock.patch(
        "apps.authn.services.send_mail", side_effect=OSError("550 user@example.com")
    ):
        with sent():
            assert reset(issue(people["user"])).status_code == 200
    assert "could not send a password changed email (OSError)" in caplog.text and "user@example.com" not in caplog.text
    assert login("user@example.com", NEW).status_code == 200
    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401


def test_a_weak_password_is_refused_and_the_link_stays_usable(people, sent):
    token = issue(people["user"])
    refused = reset(token, "password")
    assert refused.status_code == 400 and refused.json()["code"] == "invalid_password"
    assert login("user@example.com", PASSWORD).status_code == 200 and not mail.outbox
    with sent():
        assert reset(token).status_code == 200


def test_a_link_works_once(people, sent):
    token = issue(people["user"])
    with sent():
        assert reset(token).status_code == 200
    again = reset(token, "Third-strong-pass-77")
    assert again.status_code == 410 and again.json()["code"] == "token_used"


@pytest.mark.parametrize("offset, ok", [(-timedelta(microseconds=1), True), (timedelta(0), False), (timedelta(microseconds=1), False)])
def test_the_30_minute_boundary(people, sent, offset, ok):
    token = issue(people["user"])
    expires = EmailToken.objects.get().expires_at
    assert expires - EmailToken.objects.get().created_at <= timedelta(minutes=30)
    with mock.patch("django.utils.timezone.now", return_value=expires + offset), sent():
        response = reset(token)
    if ok:
        assert response.status_code == 200
    else:
        assert response.status_code == 410 and response.json()["code"] == "token_expired"
        assert login("user@example.com", PASSWORD).status_code == 200


def test_a_verification_link_cannot_reset_a_password(people):
    verify = services.issue_token(people["user"], "verify_email").token
    assert reset(verify).json()["code"] == "invalid_token"


@pytest.mark.parametrize("token", ["", "nope", "é" * 43, "a" * 129])
def test_bad_tokens(people, token):
    assert reset(token).status_code == 400


def test_an_inactive_account_cannot_reset(people):
    token = issue(people["user"])
    User.objects.filter(pk=people["user"].pk).update(is_active=False)
    response = reset(token)
    assert response.status_code == 403 and response.json()["code"] == "account_inactive"


def test_nothing_secret_is_logged(people, sent, caplog):
    with caplog.at_level(logging.DEBUG):
        with sent():
            forgot("user@example.com")
        token = link_token(mail.outbox[0])
        with sent():
            reset(token)
    assert token not in caplog.text and NEW not in caplog.text


def test_email_verification_is_still_not_needed_to_sign_in(people):
    assert people["user"].email_verified_at is None
    assert login("user@example.com").status_code == 200
