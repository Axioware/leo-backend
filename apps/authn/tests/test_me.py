"""
GET and PATCH /api/v1/auth/me/ (Stage 10, step 5): the signed-in account and its profile edits.
The service rules are tested in apps/accounts/tests/test_profile_service.py; the PostgreSQL
overlaps in pg/test_pg_profile.py.
"""

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.access.tests.drf_support import jwt_client
from apps.accounts import services as account_services
from apps.accounts.models import User
from apps.authn import sessions, views

from .helpers import PASSWORD, bearer, post, tokens_for

pytestmark = pytest.mark.django_db

URL = reverse("auth-me")
ME_KEYS = {"id", "email", "first_name", "last_name", "full_name", "phone", "email_verified", "created_at", "last_login"}
NEVER = ("password", "credentials_version", "is_staff", "is_superuser", "groups", "user_permissions", "is_active", "email_verified_at")
NEW_PASSWORD = "Another-strong-pass-42"


@pytest.fixture
def user(db):
    return User.objects.create_user(
        email="user@example.com", password=PASSWORD, first_name="Alex", last_name="Morgan", phone="(555) 010-0100",
    )


@pytest.fixture
def pair(user):
    return tokens_for("user@example.com")


def patch(client_or_pair, data, **kwargs):
    client = bearer(client_or_pair["access"]) if isinstance(client_or_pair, dict) else client_or_pair
    return client.patch(URL, data, format=kwargs.pop("format", "json"), **kwargs)


def columns(user):
    return User.objects.values().get(pk=user.pk)


def no_store(response):
    return response["Cache-Control"] == "no-store" and response["Pragma"] == "no-cache"


def client_with(authorization=None):
    client = APIClient()
    if authorization:
        client.credentials(HTTP_AUTHORIZATION=authorization)
    return client


# --- GET -----------------------------------------------------------------------------------------------------


def test_get_returns_exactly_the_documented_keys(user, pair):
    response = bearer(pair["access"]).get(URL)
    assert response.status_code == 200 and no_store(response)
    body = response.json()
    assert set(body) == ME_KEYS
    assert body["id"] == str(user.pk) and body["email"] == "user@example.com"
    assert (body["first_name"], body["last_name"], body["full_name"]) == ("Alex", "Morgan", "Alex Morgan")
    assert body["phone"] == "(555) 010-0100"
    assert body["email_verified"] is False  # not required to sign in or to read this
    assert body["last_login"] is not None and body["created_at"] is not None


def test_no_secret_or_privilege_is_ever_returned(db):
    root = User.objects.create_superuser(email="root@example.com", password=PASSWORD)
    response = bearer(tokens_for("root@example.com")["access"]).get(URL)
    body = response.json()
    assert set(body) == ME_KEYS and not set(NEVER) & set(body)
    assert root.password not in response.content.decode()


def test_email_verified_turns_true_once_verified(user, pair):
    User.objects.filter(pk=user.pk).update(email_verified_at=timezone.now())
    assert bearer(pair["access"]).get(URL).json()["email_verified"] is True


def test_full_name_is_empty_without_names_and_last_login_null_before_any_login(db):
    bare = User.objects.create_user(email="bare@example.com", password=PASSWORD)
    body = jwt_client(bare).get(URL).json()  # a token minted without a login
    assert (body["full_name"], body["first_name"], body["last_name"], body["phone"]) == ("", "", "", "")
    assert body["last_login"] is None


@pytest.mark.parametrize("method", ["get", "patch"])
def test_without_a_valid_session_it_is_401(user, method):
    revoked = tokens_for("user@example.com")
    User.objects.filter(pk=user.pk).update(credentials_version=5)
    cases = {
        "no token": client_with(),
        "garbage": client_with("Bearer not-a-token"),
        "expired": jwt_client(user, expired=True),
        "revoked": bearer(revoked["access"]),
    }
    for name, client in cases.items():
        response = getattr(client, method)(URL, {"first_name": "X"}, format="json")
        assert response.status_code == 401 and no_store(response), name
    assert columns(user)["first_name"] == "Alex"


def test_an_inactive_or_deleted_account_is_401(db):
    gone = User.objects.create_user(email="gone@example.com", password=PASSWORD)
    off = User.objects.create_user(email="off@example.com", password=PASSWORD)
    tokens = {u: tokens_for(u.email) for u in (gone, off)}
    User.objects.filter(pk=off.pk).update(is_active=False)
    User.objects.filter(pk=gone.pk).delete()
    assert bearer(tokens[off]["access"]).get(URL).json() == {"detail": "User is inactive", "code": "user_inactive"}
    assert bearer(tokens[gone]["access"]).get(URL).json() == {"detail": "User not found", "code": "user_not_found"}


def test_a_password_change_ends_access_at_once(user, pair):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW_PASSWORD)
    loaded.save()
    response = bearer(pair["access"]).get(URL)
    assert response.status_code == 401 and response.json()["code"] == "token_revoked"


def test_reading_is_not_throttled(user, pair):
    client = bearer(pair["access"])
    assert {client.get(URL).status_code for _ in range(45)} == {200}


def test_get_costs_one_query(user, django_assert_num_queries):
    client = jwt_client(user)
    with django_assert_num_queries(1):  # the signed-in user; nothing else
        assert client.get(URL).status_code == 200


@pytest.mark.parametrize("method", ["put", "post", "delete"])
def test_other_methods_are_405(user, pair, method):
    response = getattr(bearer(pair["access"]), method)(URL, {"first_name": "X"}, format="json")
    assert response.status_code == 405 and no_store(response)
    assert columns(user)["first_name"] == "Alex"


# --- PATCH ---------------------------------------------------------------------------------------------------


def test_patch_changes_the_profile_and_answers_like_get(user, pair):
    response = patch(pair, {"first_name": " Sam ", "last_name": "Lee", "phone": "+1 555 010 0199"})
    assert response.status_code == 200 and no_store(response)
    body = response.json()
    assert set(body) == ME_KEYS
    assert (body["first_name"], body["last_name"], body["full_name"], body["phone"]) == ("Sam", "Lee", "Sam Lee", "+1 555 010 0199")
    assert bearer(pair["access"]).get(URL).json() == body
    stored = columns(user)
    assert (stored["first_name"], stored["last_name"], stored["phone"]) == ("Sam", "Lee", "+1 555 010 0199")


def test_patch_changes_only_what_is_sent(user, pair):
    patch(pair, {"phone": "5550100"})
    stored = columns(user)
    assert (stored["first_name"], stored["last_name"], stored["phone"]) == ("Alex", "Morgan", "5550100")


def test_last_name_and_phone_can_be_cleared_not_the_first_name(user, pair):
    assert patch(pair, {"last_name": "", "phone": ""}).status_code == 200
    response = patch(pair, {"first_name": ""})
    assert response.status_code == 400 and response.json()["code"] == "invalid_first_name"
    stored = columns(user)
    assert (stored["first_name"], stored["last_name"], stored["phone"]) == ("Alex", "", "")


def test_patch_keeps_every_session_and_the_password(user, pair):
    other = tokens_for("user@example.com")
    assert patch(pair, {"first_name": "Sam"}).status_code == 200
    for session in (pair, other):
        assert bearer(session["access"]).get(URL).status_code == 200
    assert post("auth-refresh", {"refresh": other["refresh"]}).status_code == 200
    stored = User.objects.get(pk=user.pk)
    assert stored.credentials_version == 0 and stored.check_password(PASSWORD)


def test_email_gets_its_own_refusal(user, pair):
    response = patch(pair, {"email": "new@example.com", "first_name": "Sam"})
    assert response.status_code == 400 and no_store(response)
    assert response.json() == {
        "detail": "The login email cannot be changed here.", "code": "email_change_not_supported", "fields": ["email"],
    }
    assert columns(user)["email"] == "user@example.com" and columns(user)["first_name"] == "Alex"


@pytest.mark.parametrize("key", [
    "password", "new_password", "is_active", "is_staff", "is_superuser", "credentials_version",
    "email_verified_at", "email_verified", "id", "last_login", "created_at", "groups", "user_permissions",
    "full_name",
])
def test_every_other_field_is_refused_and_nothing_is_written(user, pair, key):
    before = columns(user)
    response = patch(pair, {"first_name": "Sam", key: True})
    assert response.status_code == 400
    assert response.json()["code"] == "unknown_field" and response.json()["fields"] == [key]
    assert columns(user) == before


def test_a_mass_assignment_attempt_changes_nothing(user, pair):
    response = patch(pair, {
        "first_name": "Sam", "is_staff": True, "is_superuser": True, "is_active": True,
        "password": "Pwned-password-123", "credentials_version": 0, "email_verified_at": "2026-01-01T00:00:00Z",
    })
    assert response.status_code == 400 and response.json()["fields"] == sorted(
        ["credentials_version", "email_verified_at", "is_active", "is_staff", "is_superuser", "password"]
    )
    stored = User.objects.get(pk=user.pk)
    assert (stored.first_name, stored.is_staff, stored.is_superuser, stored.email_verified_at) == ("Alex", False, False, None)
    assert stored.check_password(PASSWORD) and stored.credentials_version == 0


@pytest.mark.parametrize("field,value,code", [
    ("first_name", "", "invalid_first_name"),
    ("first_name", "x" * 151, "invalid_first_name"),
    ("first_name", None, "invalid_first_name"),
    ("first_name", 123, "invalid_first_name"),
    ("first_name", "A‮B", "invalid_first_name"),
    ("last_name", "a\nb", "invalid_last_name"),
    ("last_name", ["Lee"], "invalid_last_name"),
    ("phone", "123", "invalid_phone"),
    ("phone", "call me", "invalid_phone"),
    ("phone", 5550100100, "invalid_phone"),
    ("phone", "1234567890123456", "invalid_phone"),
])
def test_validation_errors_carry_a_stable_code_and_the_field(user, pair, field, value, code):
    before = columns(user)
    response = patch(pair, {field: value})
    assert response.status_code == 400 and no_store(response)
    body = response.json()
    assert (body["code"], body["fields"]) == (code, [field]) and body["detail"]
    assert columns(user) == before


def test_an_empty_body_or_a_non_object_is_refused(user, pair):
    assert patch(pair, {}).json()["code"] == "empty_update"
    response = patch(pair, ["first_name"])
    assert (response.status_code, response.json()["code"]) == (400, "invalid_request")


def test_only_json_bodies_are_accepted(user, pair):
    client = bearer(pair["access"])
    assert client.patch(URL, {"first_name": "Sam"}, format="multipart").status_code == 415
    assert client.patch(URL, "first_name=Sam", content_type="application/x-www-form-urlencoded").status_code == 415
    broken = client.patch(URL, '{"first_name": ', content_type="application/json")
    assert broken.status_code == 400 and no_store(broken)
    assert columns(user)["first_name"] == "Alex"


def test_patch_is_throttled_per_account(user, pair, db):
    other = User.objects.create_user(email="other@example.com", password=PASSWORD)
    other_pair = tokens_for("other@example.com")
    statuses = [patch(pair, {"first_name": f"Name {i}"}).status_code for i in range(30)]
    assert statuses == [200] * 30
    throttled = patch(pair, {"first_name": "One too many"})
    assert throttled.status_code == 429 and no_store(throttled)
    assert throttled.json() == {"detail": "Too many requests. Try again later.", "code": "throttled"}
    assert int(throttled["Retry-After"]) > 0
    assert columns(user)["first_name"] == "Name 29"
    assert bearer(pair["access"]).get(URL).status_code == 200  # reading still works
    assert patch(other_pair, {"first_name": "Free"}).status_code == 200  # another account is not affected
    assert columns(other)["first_name"] == "Free"


def test_patch_costs_two_queries(user, django_assert_num_queries):
    client = jwt_client(user)
    with django_assert_num_queries(2):  # the signed-in user, then the one conditional UPDATE
        assert patch(client, {"first_name": "Sam"}).status_code == 200


# --- something changes between authentication and the write (on PostgreSQL: pg/test_pg_profile.py) -------


@pytest.fixture
def meanwhile(monkeypatch):
    """Run ``action`` after the request authenticated, just before the profile write."""

    def arm(action):
        real = account_services.update_profile

        def late(user, changes):
            action()
            return real(user, changes)

        monkeypatch.setattr(views, "update_profile", late)

    return arm


def test_a_password_changed_meanwhile_is_not_restored(user, pair, meanwhile):
    def change_password():
        fresh = User.objects.get(pk=user.pk)
        fresh.set_password(NEW_PASSWORD)
        fresh.save()

    meanwhile(change_password)
    assert patch(pair, {"first_name": "Sam"}).status_code == 200
    stored = User.objects.get(pk=user.pk)
    assert stored.check_password(NEW_PASSWORD) and stored.credentials_version == 1 and stored.first_name == "Sam"
    assert bearer(pair["access"]).get(URL).json()["code"] == "token_revoked"  # and the revocation holds


def test_a_revocation_meanwhile_is_not_undone(user, pair, meanwhile):
    meanwhile(lambda: sessions.revoke_all_sessions(user))
    assert patch(pair, {"first_name": "Sam"}).status_code == 200
    assert columns(user)["credentials_version"] == 1
    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401


def test_a_verification_meanwhile_is_not_cleared(user, pair, meanwhile):
    meanwhile(lambda: User.objects.filter(pk=user.pk).update(email_verified_at=timezone.now()))
    assert patch(pair, {"first_name": "Sam"}).json()["first_name"] == "Sam"
    assert columns(user)["email_verified_at"] is not None


def test_an_account_deactivated_meanwhile_is_not_reactivated(user, pair, meanwhile):
    meanwhile(lambda: User.objects.filter(pk=user.pk).update(is_active=False))
    response = patch(pair, {"first_name": "Sam"})
    assert response.status_code == 403 and no_store(response)
    assert response.json() == {"detail": "This account is not active.", "code": "account_inactive"}
    stored = columns(user)
    assert stored["is_active"] is False and stored["first_name"] == "Alex"
