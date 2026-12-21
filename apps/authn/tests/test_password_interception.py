"""
Every real password change bumps ``credentials_version`` (ending every API session), whatever
path changed it; nothing else does; and a stale instance can never write an old hash or an old
version back. The PostgreSQL versions with real overlap are in pg/test_pg_passwords.py.
"""

from io import StringIO
from unittest import mock

import pytest
from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.authn import services

from .helpers import PASSWORD, bearer, login, tokens_for

pytestmark = pytest.mark.django_db

NEW = "Another-strong-pass-42"
UPGRADE = ["apps.authn.tests.hashers.FastPBKDF2", "django.contrib.auth.hashers.MD5PasswordHasher"]


@pytest.fixture
def user(db):
    return User.objects.create_user(email="u@example.com", password=PASSWORD)


def version(user):
    return User.objects.values_list("credentials_version", flat=True).get(pk=user.pk)


def stored_hash(user):
    return User.objects.values_list("password", flat=True).get(pk=user.pk)


def me_url():
    return reverse("invitation-list", kwargs={"company_id": "00000000-0000-0000-0000-000000000001"})


def assert_session_ended(pair):
    assert bearer(pair["access"]).get(me_url()).json()["code"] == "token_revoked"


# --- what counts as a password change -----------------------------------------------------------------


def test_a_new_user_starts_at_version_zero(user):
    assert version(user) == 0


def test_set_password_and_save_bumps_the_version_once(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW)
    loaded.save()
    assert version(user) == 1 and loaded.credentials_version == 1  # the instance holds the real value
    assert User.objects.get(pk=user.pk).check_password(NEW)


def test_update_fields_password_still_writes_the_version(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW)
    loaded.save(update_fields=["password"])
    assert version(user) == 1


def test_update_fields_without_password_does_not_write_it(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW)
    loaded.first_name = "Ann"
    loaded.save(update_fields=["first_name"])  # the caller asked not to write the password
    assert version(user) == 0 and User.objects.get(pk=user.pk).check_password(PASSWORD)


def test_set_unusable_password_is_a_change(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_unusable_password()
    loaded.save()
    assert version(user) == 1 and not User.objects.get(pk=user.pk).has_usable_password()


def test_assigning_a_new_hash_directly_is_a_change(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.password = make_password(NEW)
    loaded.save()
    assert version(user) == 1


def test_saving_twice_after_one_change_bumps_once(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW)
    loaded.save()
    loaded.first_name = "Ann"
    loaded.save()
    assert version(user) == 1


def test_profile_saves_never_bump(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.first_name = "Ann"
    loaded.save()
    User.objects.only("email").get(pk=user.pk).save()  # deferred password
    assert version(user) == 0 and User.objects.get(pk=user.pk).first_name == "Ann"


def test_naming_email_verified_at_still_writes_it(user):
    from django.utils import timezone

    loaded = User.objects.get(pk=user.pk)
    loaded.email_verified_at = timezone.now()
    loaded.save()  # a full save leaves the server-managed column alone
    assert User.objects.get(pk=user.pk).email_verified_at is None
    loaded.save(update_fields=["email_verified_at"])
    assert User.objects.get(pk=user.pk).email_verified_at is not None


def test_a_failed_save_leaves_no_expression_on_the_instance(user):
    loaded = User.objects.get(pk=user.pk)
    loaded.set_password(NEW)
    with mock.patch("django.contrib.auth.base_user.AbstractBaseUser.save", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            loaded.save()
    assert loaded.credentials_version == 0 and version(user) == 0


# --- stale instances ----------------------------------------------------------------------------------


def test_a_stale_profile_save_cannot_undo_a_password_reset(user, sent):
    stale = User.objects.get(pk=user.pk)  # loaded before the reset
    issued = services.issue_token(user, "password_reset")
    with sent():
        services.reset_password(issued.token, NEW)
    new_hash, new_version = stored_hash(user), version(user)
    stale.first_name = "Edited"
    stale.save()  # a full save from the stale instance
    assert stored_hash(user) == new_hash and version(user) == new_version == 1
    assert User.objects.get(pk=user.pk).email_verified_at is not None  # the reset's verification stays
    assert login("u@example.com", NEW).status_code == 200 and login("u@example.com", PASSWORD).status_code == 401
    assert User.objects.get(pk=user.pk).first_name == "Edited"


def test_two_stale_instances_changing_the_password_both_count(user):
    first, second = User.objects.get(pk=user.pk), User.objects.get(pk=user.pk)
    first.set_password(NEW)
    first.save()
    second.set_password("Third-strong-pass-77")
    second.save()
    assert version(user) == 2 and second.credentials_version == 2


def test_an_admin_profile_edit_cannot_restore_an_old_hash(user, client, sent):
    admin = User.objects.create_superuser(email="admin@example.com", password=PASSWORD)
    client.force_login(admin)
    issued = services.issue_token(user, "password_reset")
    with sent():
        services.reset_password(issued.token, NEW)
    new_hash = stored_hash(user)
    response = client.post(
        reverse("admin:accounts_user_change", args=[user.pk]),
        {"email": "u@example.com", "first_name": "Edited", "last_name": "", "phone": "", "is_active": "on"},
    )
    assert response.status_code == 302, response.content[:500]
    assert stored_hash(user) == new_hash and version(user) == 1
    assert User.objects.get(pk=user.pk).first_name == "Edited"


# --- every path ends the API sessions ------------------------------------------------------------------


def test_the_django_admin_password_form_ends_api_sessions(user, client):
    pair = tokens_for("u@example.com")
    admin = User.objects.create_superuser(email="admin@example.com", password=PASSWORD)
    client.force_login(admin)
    response = client.post(
        reverse("admin:auth_user_password_change", args=[user.pk]),
        {"password1": NEW, "password2": NEW, "usable_password": "true"},
    )
    assert response.status_code == 302, response.content[:500]
    assert version(user) == 1
    assert_session_ended(pair)
    from .helpers import post

    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401
    assert login("u@example.com", NEW).status_code == 200


def test_disabling_password_login_in_the_admin_ends_api_sessions(user, client):
    pair = tokens_for("u@example.com")
    admin = User.objects.create_superuser(email="admin@example.com", password=PASSWORD)
    client.force_login(admin)
    response = client.post(reverse("admin:auth_user_password_change", args=[user.pk]), {"usable_password": "false", "unset-password": "1"})
    assert response.status_code == 302
    assert version(user) == 1
    assert_session_ended(pair)


def test_manage_py_changepassword_ends_api_sessions(user):
    pair = tokens_for("u@example.com")
    with mock.patch("getpass.getpass", return_value=NEW):
        call_command("changepassword", "u@example.com", stdout=StringIO())
    assert version(user) == 1
    assert_session_ended(pair)


def test_createsuperuser_starts_at_version_zero(db):
    with mock.patch.dict("os.environ", {"DJANGO_SUPERUSER_PASSWORD": NEW}):
        call_command("createsuperuser", "--noinput", "--email", "root@example.com", stdout=StringIO())
    assert User.objects.get(email="root@example.com").credentials_version == 0


# --- hash upgrades are not password changes --------------------------------------------------------------


def test_a_hash_upgrade_at_login_keeps_every_session(user):
    pair = tokens_for("u@example.com")  # stored with MD5, the test hasher
    old_hash = stored_hash(user)
    with override_settings(PASSWORD_HASHERS=UPGRADE):
        assert login("u@example.com").status_code == 200  # Django re-hashes with the preferred hasher
        assert stored_hash(user) != old_hash and stored_hash(user).startswith("fast_pbkdf2$")
        assert version(user) == 0
        assert bearer(pair["access"]).get(me_url()).status_code != 401  # the earlier session lives on
        assert login("u@example.com").status_code == 200


def test_a_hash_upgrade_never_restores_a_password_changed_meanwhile(user):
    with override_settings(PASSWORD_HASHERS=UPGRADE):
        stale = User.objects.get(pk=user.pk)  # e.g. loaded by a login just before a reset
        changer = User.objects.get(pk=user.pk)
        changer.set_password(NEW)
        changer.save()
        assert stale.check_password(PASSWORD)  # matched the OLD hash and tries to upgrade it
        assert User.objects.get(pk=user.pk).check_password(NEW)  # the new password stands
        assert version(user) == 1
        assert stale.password == stored_hash(user)  # the stale instance now holds the database's hash
