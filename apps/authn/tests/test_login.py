import hashlib
import logging
from unittest import mock

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.accounts.models import User

from .helpers import PASSWORD, fresh_ip, login, post

pytestmark = pytest.mark.django_db


@pytest.fixture
def people(db):
    return {
        "invited": User.objects.create_user(email="invited@example.com", password=PASSWORD),  # never verified
        "verified": User.objects.create_user(email="verified@example.com", password=PASSWORD, email_verified_at=timezone.now()),
        "inactive": User.objects.create_user(email="inactive@example.com", password=PASSWORD, is_active=False),
        "nopass": User.objects.create_user(email="nopass@example.com", password=None),
    }


def test_success_returns_a_token_pair_and_never_asks_for_verification(people):
    for email in ("invited@example.com", "verified@example.com"):
        response = login(email)
        assert response.status_code == 200 and set(response.json()) == {"access", "refresh"}
        assert response["Cache-Control"] == "no-store"
    assert people["invited"].email_verified_at is None  # and it was not needed


def test_the_address_is_normalized(people):
    assert login("  Invited@Example.COM ").status_code == 200


def test_last_login_is_recorded(people):
    assert User.objects.get(pk=people["invited"].pk).last_login is None
    login("invited@example.com")
    assert User.objects.get(pk=people["invited"].pk).last_login is not None


def test_claims_carry_no_workspace_permission_or_email(people):
    pair = login("invited@example.com").json()
    for kind in ("access", "refresh"):
        claims = token_backend.decode(pair[kind])
        assert set(claims) == {"token_type", "exp", "iat", "jti", "user_id", "cv", "sst"}
        assert claims["user_id"] == str(people["invited"].pk) and claims["cv"] == 0
        assert "example.com" not in str(claims)
    access, refresh = token_backend.decode(pair["access"]), token_backend.decode(pair["refresh"])
    assert access["exp"] - access["iat"] == 15 * 60 and refresh["exp"] - refresh["iat"] == 7 * 86400


def test_the_refresh_token_is_not_stored_in_the_database(people):
    pair = login("invited@example.com").json()
    row = OutstandingToken.objects.get()
    assert row.token == hashlib.sha256(pair["refresh"].encode()).hexdigest()
    assert pair["refresh"] not in str(list(OutstandingToken.objects.values()))


@pytest.mark.parametrize("email, password", [
    ("invited@example.com", "wrong-password-1"), ("nobody@example.com", PASSWORD),
    ("inactive@example.com", PASSWORD),  # the right password of a deactivated account
    ("nopass@example.com", PASSWORD), ("not an address", PASSWORD), ("x" * 254, PASSWORD),
])
def test_every_failure_is_the_same_401(people, email, password):
    reference = login("invited@example.com", "wrong-password-1")
    response = login(email, password)
    assert response.status_code == 401 and response.json() == reference.json()
    assert response.json()["code"] == "invalid_credentials"
    assert response["WWW-Authenticate"] == 'Bearer realm="api"' and response["Cache-Control"] == "no-store"


def test_an_unknown_address_still_costs_a_password_hash(people):
    with mock.patch.object(User, "set_password", autospec=True) as spent:
        login("nobody@example.com")
    assert spent.call_count == 1  # Django's backend hashes a dummy: no timing difference to a real account


def test_a_malformed_body_is_a_plain_400(people):
    assert post("auth-login", {}).status_code == 400
    assert post("auth-login", {"email": "a@b.com"}).status_code == 400
    assert post("auth-login", {"email": "", "password": PASSWORD}).status_code == 400  # blank = malformed, says nothing about accounts


# --- counting failures -------------------------------------------------------------------------------------------


def test_five_failures_from_one_client_lock_that_client_and_address_pair(people):
    ip = fresh_ip()
    for _ in range(5):
        assert login("invited@example.com", "bad-pass-123", ip=ip).status_code == 401
    locked = login("invited@example.com", PASSWORD, ip=ip)  # even the right password is refused now
    assert locked.status_code == 429 and locked.json()["code"] == "too_many_attempts"
    assert locked["Retry-After"] == "900" and locked["Cache-Control"] == "no-store"
    assert login("invited@example.com", PASSWORD, ip=fresh_ip()).status_code == 200  # another client is not locked out
    assert login("verified@example.com", PASSWORD, ip=ip).status_code == 200  # nor is another account


def test_an_unknown_address_locks_in_exactly_the_same_way(people):
    ip = fresh_ip()
    for _ in range(5):
        login("nobody@example.com", "bad-pass-123", ip=ip)
    assert login("nobody@example.com", PASSWORD, ip=ip).status_code == 429


def test_twenty_failures_across_clients_lock_the_address_everywhere(people):
    for _ in range(20):
        assert login("invited@example.com", "bad-pass-123").status_code == 401
    assert login("invited@example.com", PASSWORD).status_code == 429
    assert login("verified@example.com", PASSWORD).status_code == 200


def test_a_success_clears_that_clients_count(people):
    ip = fresh_ip()
    for _ in range(4):
        login("invited@example.com", "bad-pass-123", ip=ip)
    assert login("invited@example.com", PASSWORD, ip=ip).status_code == 200
    for _ in range(4):
        assert login("invited@example.com", "bad-pass-123", ip=ip).status_code == 401  # a fresh count of 4, not 8


def test_the_failure_counters_do_not_contain_the_address(people):
    from django.core.cache import cache

    login("invited@example.com", "bad-pass-123")
    keys = list(cache._cache.keys()) if hasattr(cache, "_cache") else []
    assert keys and not any("invited" in str(key) or "example.com" in str(key) for key in keys)


def test_login_is_throttled_per_client(people):
    ip = fresh_ip()
    for _ in range(10):
        login("verified@example.com", PASSWORD, ip=ip)
    over = login("verified@example.com", PASSWORD, ip=ip)
    assert over.status_code == 429 and over.json()["code"] == "throttled" and "Retry-After" in over


def test_a_forged_forwarded_for_header_does_not_create_a_new_throttle_bucket(people):
    ip = fresh_ip()
    for n in range(10):
        APIClient().post(reverse("auth-login"), {"email": "verified@example.com", "password": PASSWORD},
                         format="json", REMOTE_ADDR=ip, HTTP_X_FORWARDED_FOR=f"203.0.113.{n}")
    spoofed = APIClient().post(reverse("auth-login"), {"email": "verified@example.com", "password": PASSWORD},
                               format="json", REMOTE_ADDR=ip, HTTP_X_FORWARDED_FOR="198.51.100.9")
    assert spoofed.status_code == 429


def test_a_stale_authorization_header_does_not_break_the_public_call(people):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer junk")
    response = client.post(reverse("auth-login"), {"email": "verified@example.com", "password": PASSWORD},
                           format="json", REMOTE_ADDR=fresh_ip())
    assert response.status_code == 200


def test_nothing_secret_is_logged(people, caplog):
    with caplog.at_level(logging.DEBUG):
        pair = login("invited@example.com").json()
        login("invited@example.com", "bad-pass-123")
    assert pair["access"] not in caplog.text and pair["refresh"] not in caplog.text
    assert PASSWORD not in caplog.text and "bad-pass-123" not in caplog.text
