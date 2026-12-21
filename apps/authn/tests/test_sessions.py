import logging
import time
from datetime import timedelta

import jwt as pyjwt
import pytest
from django.conf import settings
from django.contrib.auth import authenticate
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.models import User
from apps.authn import jwt as session_jwt
from apps.authn import sessions

from .helpers import PASSWORD, bearer, fresh_ip, login, now, post, tokens_for

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(db):
    return User.objects.create_user(email="person@example.com", password=PASSWORD)


def refresh(raw):
    return post("auth-refresh", {"refresh": raw})


def logout(raw):
    return post("auth-logout", {"refresh": raw})


def same_401(response):
    assert response.status_code == 401
    assert response.json() == {"detail": "This session is not valid. Sign in again.", "code": "token_invalid"}
    assert response["WWW-Authenticate"] == 'Bearer realm="api"' and response["Cache-Control"] == "no-store"


# --- rotation ------------------------------------------------------------------------------------------------------


def test_a_refresh_token_works_once_and_is_replaced(user):
    first = tokens_for("person@example.com")
    response = refresh(first["refresh"])
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    second = response.json()
    assert second["refresh"] != first["refresh"] and second["access"] != first["access"]
    same_401(refresh(first["refresh"]))  # spent
    assert refresh(second["refresh"]).status_code == 200  # the new one is good


def test_the_session_start_is_carried_and_the_lifetimes_are_kept(user):
    first = tokens_for("person@example.com")
    second = refresh(first["refresh"]).json()
    a, b = token_backend.decode(first["refresh"]), token_backend.decode(second["refresh"])
    assert a["sst"] == b["sst"] and a["jti"] != b["jti"] and a["cv"] == b["cv"] == 0
    assert b["exp"] - b["iat"] == 7 * 86400
    access = token_backend.decode(second["access"])
    assert access["exp"] - access["iat"] == 15 * 60 and access["sst"] == a["sst"]
    assert set(b) == {"token_type", "exp", "iat", "jti", "user_id", "cv", "sst"}


def test_a_spent_token_logs_a_warning_without_the_token_and_revokes_nothing_else(user, caplog):
    first = tokens_for("person@example.com")
    other_session = tokens_for("person@example.com")
    second = refresh(first["refresh"]).json()
    with caplog.at_level(logging.WARNING):
        same_401(refresh(first["refresh"]))
    assert "spent refresh token" in caplog.text and str(user.pk) in caplog.text
    assert first["refresh"] not in caplog.text and second["refresh"] not in caplog.text
    assert refresh(second["refresh"]).status_code == 200  # the live chain survives
    assert refresh(other_session["refresh"]).status_code == 200  # and so does another device


def test_the_session_is_capped_at_30_days(user):
    assert settings.AUTH_SESSION_MAX_DAYS == 30
    old = session_jwt.new_pair(user, session_start=now() - 29 * 86400)
    assert refresh(old["refresh"]).status_code == 200
    expired = session_jwt.new_pair(user, session_start=now() - 31 * 86400)
    same_401(refresh(expired["refresh"]))


def test_a_rotation_never_extends_the_cap(user):
    pair = session_jwt.new_pair(user, session_start=now() - 29 * 86400)
    nxt = refresh(pair["refresh"]).json()
    assert token_backend.decode(nxt["refresh"])["sst"] == token_backend.decode(pair["refresh"])["sst"]


def test_a_changed_credentials_version_ends_the_session(user):
    pair = tokens_for("person@example.com")
    User.objects.filter(pk=user.pk).update(credentials_version=1)
    same_401(refresh(pair["refresh"]))


def test_an_inactive_or_deleted_account_cannot_refresh(user):
    pair = tokens_for("person@example.com")
    User.objects.filter(pk=user.pk).update(is_active=False)
    same_401(refresh(pair["refresh"]))
    gone = User.objects.create_user(email="gone@example.com", password=PASSWORD)
    other = tokens_for("gone@example.com")
    gone.delete()
    same_401(refresh(other["refresh"]))  # a clean 401, not a 500


def test_a_signed_token_we_never_issued_is_refused(user):
    forged = RefreshToken()
    forged["user_id"], forged["cv"], forged["sst"] = str(user.pk), 0, now()
    same_401(refresh(str(forged)))  # valid signature, no outstanding record


@pytest.mark.parametrize("kind", ["garbage", "empty", "huge", "access_as_refresh", "other_key", "alg_none", "expired", "no_claims", "wrong_user_id", "non_ascii"])
def test_every_kind_of_bad_token_is_the_same_401(user, kind):
    good = tokens_for("person@example.com")
    claims = token_backend.decode(good["refresh"])
    bad = {
        "garbage": "not-a-token", "empty": "", "huge": "a" * 5000, "non_ascii": "é" * 50,
        "access_as_refresh": good["access"],
        "other_key": pyjwt.encode(claims, "another-secret-key-" * 4, algorithm="HS256"),
        "alg_none": pyjwt.encode(claims, None, algorithm="none"),
        "expired": pyjwt.encode({**claims, "exp": int(time.time()) - 10}, settings.SECRET_KEY, algorithm="HS256"),
        "no_claims": pyjwt.encode({"token_type": "refresh", "exp": int(time.time()) + 100}, settings.SECRET_KEY, algorithm="HS256"),
        "wrong_user_id": pyjwt.encode({**claims, "user_id": "not-a-uuid"}, settings.SECRET_KEY, algorithm="HS256"),
    }[kind]
    response = refresh(bad) if kind != "empty" else post("auth-refresh", {"refresh": "x"})
    same_401(response)
    assert refresh(good["refresh"]).status_code == 200  # none of that spent the real token


def test_a_missing_field_is_a_plain_400(user):
    assert post("auth-refresh", {}).status_code == 400 and post("auth-logout", {}).status_code == 400


def test_refresh_and_logout_are_throttled_per_client(user):
    ip = fresh_ip()
    for _ in range(30):
        post("auth-refresh", {"refresh": "x"}, ip=ip)
    over = post("auth-logout", {"refresh": "x"}, ip=ip)  # the two share one budget
    assert over.status_code == 429 and over.json()["code"] == "throttled"


# --- logout -----------------------------------------------------------------------------------------------------


def test_logout_ends_that_refresh_token_only(user):
    one, two = tokens_for("person@example.com"), tokens_for("person@example.com")
    response = logout(one["refresh"])
    assert response.status_code == 204 and response["Cache-Control"] == "no-store"
    same_401(refresh(one["refresh"]))
    assert refresh(two["refresh"]).status_code == 200
    assert BlacklistedToken.objects.count() == 2  # the logged-out one, and the rotated one


@pytest.mark.parametrize("raw", ["garbage", "a" * 5000, "é" * 20])
def test_logout_is_silent_for_anything(user, raw):
    assert logout(raw).status_code == 204


def test_logout_is_idempotent_and_accepts_a_spent_or_expired_token(user):
    pair = tokens_for("person@example.com")
    assert logout(pair["refresh"]).status_code == 204 and logout(pair["refresh"]).status_code == 204
    nxt = refresh(tokens_for("person@example.com")["refresh"]).json()
    assert logout(nxt["refresh"]).status_code == 204
    claims = token_backend.decode(nxt["refresh"])
    expired = pyjwt.encode({**claims, "exp": int(time.time()) - 10}, settings.SECRET_KEY, algorithm="HS256")
    assert logout(expired).status_code == 204


# --- ending every session ---------------------------------------------------------------------------------------


def test_revoke_all_sessions_ends_access_and_refresh_everywhere(user):
    one, two = tokens_for("person@example.com"), tokens_for("person@example.com")
    version = sessions.revoke_all_sessions(user)
    assert version == 1 and user.credentials_version == 1
    for pair in (one, two):
        same_401(refresh(pair["refresh"]))
    assert BlacklistedToken.objects.count() == 2
    again = tokens_for("person@example.com")  # signing in again works, under the new version
    assert token_backend.decode(again["refresh"])["cv"] == 1 and refresh(again["refresh"]).status_code == 200


def test_revoke_all_is_repeatable_and_leaves_other_accounts_alone(user):
    other = User.objects.create_user(email="other@example.com", password=PASSWORD)
    theirs = tokens_for("other@example.com")
    assert sessions.revoke_all_sessions(user) == 1 and sessions.revoke_all_sessions(user) == 2
    assert refresh(theirs["refresh"]).status_code == 200
    assert User.objects.get(pk=other.pk).credentials_version == 0
