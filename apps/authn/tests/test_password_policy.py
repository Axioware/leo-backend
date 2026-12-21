"""
Stage 10, step 5, decision D6: a NEW password needs at least 10 characters, on every path that
sets one (registration, invitation acceptance, reset, change, the Django admin forms and
``manage.py changepassword``). Existing shorter passwords keep signing in; nobody is forced to
reset. One setting (AUTH_PASSWORD_VALIDATORS) drives every path through ``validate_password``.
"""

from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.authn import services
from apps.authn.models import EmailToken, PendingRegistration
from apps.common import tokens
from apps.invitations.tests.helpers import emailed, invite

from .helpers import PASSWORD, bearer, login, post, tokens_for

pytestmark = pytest.mark.django_db

NINE, TEN = "Qz7#mP2vX", "Qz7#mP2vXk"  # pass every other validator; only the length differs
SHORT_EXISTING = "Pa55w0rd"  # 8 characters, set before the rule (no validation at login)


def code_of(response):
    return response.json().get("code")


def test_the_rule_is_ten_characters():
    minimum = next(v for v in settings.AUTH_PASSWORD_VALIDATORS if v["NAME"].endswith("MinimumLengthValidator"))
    assert minimum["OPTIONS"] == {"min_length": 10}
    with pytest.raises(ValidationError) as info:
        validate_password(NINE)
    assert [e.code for e in info.value.error_list] == ["password_too_short"]
    assert "at least 10 characters" in info.value.messages[0]
    validate_password(TEN)


def test_registration_completion(settings, catalog):
    settings.SELF_REGISTRATION_ENABLED = True
    raw, digest = tokens.new_token()
    PendingRegistration.objects.create(
        email="new@example.com", token_digest=digest, expires_at=timezone.now() + timedelta(hours=1)
    )

    def complete(password):
        return APIClient().post(reverse("auth-register-complete"), {
            "token": raw, "password": password, "workspace_name": "Acme Homes",
        }, format="json")

    refused = complete(NINE)
    assert (refused.status_code, code_of(refused)) == (400, "invalid_password")
    assert not User.objects.filter(email="new@example.com").exists()
    assert complete(TEN).status_code == 201  # the same link: the refusal did not spend it
    assert User.objects.get(email="new@example.com").check_password(TEN)


def test_invitation_acceptance_with_a_new_account(ivt):
    token = emailed(invite(ivt, email="newbie@example.com"))  # a new account needs the emailed link

    def accept(password):
        return APIClient().post(reverse("invitation-accept"), {"token": token, "password": password}, format="json")

    refused = accept(NINE)
    assert (refused.status_code, code_of(refused)) == (400, "invalid_password")
    assert not User.objects.filter(email="newbie@example.com").exists()
    assert accept(TEN).status_code == 201
    assert User.objects.get(email="newbie@example.com").check_password(TEN)


def test_password_reset(db):
    user = User.objects.create_user(email="r@example.com", password=PASSWORD)
    raw = services.issue_token(user, EmailToken.Purpose.PASSWORD_RESET).token
    refused = post("auth-password-reset", {"token": raw, "password": NINE})
    assert (refused.status_code, code_of(refused)) == (400, "invalid_password")
    assert User.objects.get(pk=user.pk).check_password(PASSWORD)
    assert post("auth-password-reset", {"token": raw, "password": TEN}).status_code == 200  # link still unspent
    assert User.objects.get(pk=user.pk).check_password(TEN)


def test_password_change(db):
    User.objects.create_user(email="c@example.com", password=PASSWORD)
    client = bearer(tokens_for("c@example.com")["access"])
    url = reverse("auth-password-change")
    refused = client.post(url, {"current_password": PASSWORD, "new_password": NINE}, format="json")
    assert (refused.status_code, code_of(refused)) == (400, "invalid_password")
    assert client.post(url, {"current_password": PASSWORD, "new_password": TEN}, format="json").status_code == 200
    assert login("c@example.com", TEN).status_code == 200


@pytest.fixture
def admin_client(client, db):
    client.force_login(User.objects.create_superuser(email="root@example.com", password=PASSWORD))
    return client


def test_django_admin_add_user(admin_client):
    url = reverse("admin:accounts_user_add")
    refused = admin_client.post(url, {"email": "added@example.com", "password1": NINE, "password2": NINE})
    assert refused.status_code == 200 and "at least 10 characters" in refused.content.decode()
    assert not User.objects.filter(email="added@example.com").exists()
    created = admin_client.post(url, {"email": "added@example.com", "password1": TEN, "password2": TEN})
    assert created.status_code == 302, created.content[:500]
    assert User.objects.get(email="added@example.com").check_password(TEN)


def test_django_admin_password_change(admin_client):
    user = User.objects.create_user(email="u@example.com", password=PASSWORD)
    url = reverse("admin:auth_user_password_change", args=[user.pk])
    refused = admin_client.post(url, {"password1": NINE, "password2": NINE, "usable_password": "true"})
    assert refused.status_code == 200 and "at least 10 characters" in refused.content.decode()
    stored = User.objects.get(pk=user.pk)
    assert stored.check_password(PASSWORD) and stored.credentials_version == 0
    changed = admin_client.post(url, {"password1": TEN, "password2": TEN, "usable_password": "true"})
    assert changed.status_code == 302, changed.content[:500]
    stored = User.objects.get(pk=user.pk)
    assert stored.check_password(TEN) and stored.credentials_version == 1


def test_manage_py_changepassword(db):
    user = User.objects.create_user(email="cmd@example.com", password=PASSWORD)
    with mock.patch("getpass.getpass", return_value=NINE), pytest.raises(CommandError):
        call_command("changepassword", "cmd@example.com", stdout=StringIO(), stderr=StringIO())
    assert User.objects.get(pk=user.pk).check_password(PASSWORD)
    with mock.patch("getpass.getpass", return_value=TEN):
        call_command("changepassword", "cmd@example.com", stdout=StringIO())
    assert User.objects.get(pk=user.pk).check_password(TEN)


# --- existing shorter passwords keep working -------------------------------------------------------------


def test_an_existing_short_password_still_signs_in_and_is_not_forced_to_change(db):
    User.objects.create_user(email="old@example.com", password=SHORT_EXISTING)  # no validation here
    response = login("old@example.com", SHORT_EXISTING)
    assert response.status_code == 200 and set(response.json()) == {"access", "refresh"}  # a plain session
    pair = response.json()
    assert bearer(pair["access"]).get(reverse("auth-me")).status_code == 200
    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 200


def test_an_existing_short_password_can_be_replaced_by_a_long_one(db):
    User.objects.create_user(email="old@example.com", password=SHORT_EXISTING)
    client = bearer(tokens_for("old@example.com", SHORT_EXISTING)["access"])
    url = reverse("auth-password-change")
    assert client.post(url, {"current_password": SHORT_EXISTING, "new_password": TEN}, format="json").status_code == 200
    assert login("old@example.com", TEN).status_code == 200
