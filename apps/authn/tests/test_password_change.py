import logging
from unittest import mock

import pytest
from django.core import mail
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User

from .helpers import PASSWORD, bearer, login, post, tokens_for

pytestmark = pytest.mark.django_db

NEW = "Another-strong-pass-42"
URL = reverse("auth-password-change")
ANY_API = reverse("invitation-list", kwargs={"company_id": "00000000-0000-0000-0000-000000000001"})


@pytest.fixture
def user(db):
    return User.objects.create_user(email="user@example.com", password=PASSWORD)


def change(pair, current=PASSWORD, new=NEW):
    return bearer(pair["access"]).post(URL, {"current_password": current, "new_password": new}, format="json")


def test_a_change_keeps_this_device_and_ends_every_other_session(user, sent):
    here, elsewhere = tokens_for("user@example.com"), tokens_for("user@example.com")
    with sent():
        response = change(here)
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    fresh = response.json()
    assert set(fresh) == {"access", "refresh"}
    # The new pair works; every earlier token (this device's included) is dead.
    assert bearer(fresh["access"]).get(ANY_API).status_code != 401
    assert post("auth-refresh", {"refresh": fresh["refresh"]}).status_code == 200
    for old in (here, elsewhere):
        assert bearer(old["access"]).get(ANY_API).json()["code"] == "token_revoked"
        assert post("auth-refresh", {"refresh": old["refresh"]}).status_code == 401
    assert login("user@example.com", PASSWORD).status_code == 401
    assert login("user@example.com", NEW).status_code == 200
    user.refresh_from_db()
    assert user.credentials_version == 1


def test_the_owner_is_told(user, sent):
    with sent():
        change(tokens_for("user@example.com"))
    assert [m.subject for m in mail.outbox] == ["Your LEO CRM password was changed"]
    assert NEW not in mail.outbox[0].body


def test_a_notification_failure_keeps_the_change(user, sent, caplog):
    pair = tokens_for("user@example.com")
    with caplog.at_level(logging.ERROR, logger="apps.authn"), mock.patch(
        "apps.authn.services.send_mail", side_effect=OSError("550 user@example.com")
    ):
        with sent():
            assert change(pair).status_code == 200
    assert "user@example.com" not in caplog.text and login("user@example.com", NEW).status_code == 200


def test_a_wrong_current_password_changes_nothing(user):
    pair = tokens_for("user@example.com")
    response = change(pair, current="not-my-password")
    assert response.status_code == 400 and response.json()["code"] == "invalid_current_password"
    assert login("user@example.com", PASSWORD).status_code == 200
    assert bearer(pair["access"]).get(ANY_API).status_code != 401  # the session is untouched


def test_five_wrong_current_passwords_then_locked(user):
    pair = tokens_for("user@example.com")
    for _ in range(5):
        assert change(pair, current="nope-nope-nope").status_code == 400
    locked = change(pair)  # even the right one, for the window
    assert locked.status_code == 429 and locked.json()["code"] == "too_many_attempts" and locked["Retry-After"] == "900"


def test_a_success_resets_the_count(user):
    pair = tokens_for("user@example.com")
    for _ in range(4):
        change(pair, current="nope-nope-nope")
    pair = change(pair).json()
    for _ in range(4):
        assert change(pair, current="nope-nope-nope", new="Third-strong-pass-77").status_code == 400
    assert change(pair, current=NEW, new="Third-strong-pass-77").status_code == 200


def test_a_weak_new_password_is_refused(user):
    pair = tokens_for("user@example.com")
    response = change(pair, new="password")
    assert response.status_code == 400 and response.json()["code"] == "invalid_password"
    assert login("user@example.com", PASSWORD).status_code == 200


def test_signing_in_is_required(user):
    anonymous = APIClient().post(URL, {"current_password": PASSWORD, "new_password": NEW}, format="json")
    assert anonymous.status_code == 401


def test_a_revoked_token_cannot_change_the_password(user):
    pair = tokens_for("user@example.com")
    assert change(pair).status_code == 200
    assert change(pair, current=NEW, new="Third-strong-pass-77").status_code == 401  # old access token


def test_missing_fields_are_a_plain_400(user):
    pair = tokens_for("user@example.com")
    assert bearer(pair["access"]).post(URL, {}, format="json").status_code == 400


def test_change_is_throttled_per_account(user):
    pair = tokens_for("user@example.com")
    # A weak new password is refused without counting as a wrong current password.
    codes = [change(pair, new="password").status_code for _ in range(10)]
    assert codes == [400] * 10
    throttled = change(pair, new="password")
    assert throttled.status_code == 429 and throttled.json()["code"] == "throttled" and "Retry-After" in throttled


def test_nothing_secret_is_logged(user, sent, caplog):
    with caplog.at_level(logging.DEBUG):
        with sent():
            change(tokens_for("user@example.com"))
    assert PASSWORD not in caplog.text and NEW not in caplog.text
