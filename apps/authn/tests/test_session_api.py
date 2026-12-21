"""Real tokens against real endpoints: tenancy, permissions, deactivation, multi-workspace, invitations."""

import time

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.access.actors import Actor
from apps.accounts.models import CompanyMembership, User
from apps.authn import sessions
from apps.invitations import services as invitation_services

from .helpers import bearer, fresh_ip, login, post, tokens_for

pytestmark = pytest.mark.django_db

PW = "pw-12345!x"  # the password the shared access fixtures give their users


@pytest.fixture
def world(ivt):
    return ivt


def listing(client, company):
    return client.get(reverse("invitation-list", kwargs={"company_id": company.pk}))


def sign_in(email, password=PW):
    response = login(email, password)
    assert response.status_code == 200, response.content
    return bearer(response.json()["access"]), response.json()


def test_a_real_token_reaches_the_company_it_belongs_to_and_no_other(world):
    client, _ = sign_in("admin@example.com")
    assert listing(client, world["c1"]).status_code == 200
    assert listing(client, world["c2"]).status_code == 404  # not a member there: generic 404


def test_read_only_and_plain_users_are_still_refused_on_writes_and_restricted_reads(world):
    client, _ = sign_in("ro@example.com")
    assert listing(client, world["c1"]).status_code == 403  # lacks team.invites
    created = client.post(reverse("invitation-list", kwargs={"company_id": world["c1"].pk}),
                          {"email": "x@example.com"}, format="json")
    assert created.status_code == 403


def test_no_token_or_a_refresh_token_or_a_tampered_one_is_a_401(world):
    anonymous = APIClient().get(reverse("invitation-list", kwargs={"company_id": world["c1"].pk}))
    assert anonymous.status_code == 401 and "WWW-Authenticate" in anonymous
    _, pair = sign_in("admin@example.com")
    for bad in (pair["refresh"], pair["access"][:-3] + "abc", "junk"):
        refused = listing(bearer(bad), world["c1"])
        assert refused.status_code == 401 and refused.json()["code"] == "token_not_valid"  # SimpleJWT's own body, unchanged


def test_an_access_token_without_the_version_claim_is_refused(world):
    admin = world["admin"].user
    token = AccessToken()
    token["user_id"] = str(admin.pk)  # signed by us, but no "cv"
    refused = listing(bearer(str(token)), world["c1"])
    assert refused.status_code == 401 and refused.json()["code"] == "token_revoked"


def test_deactivation_ends_access_on_the_next_request_and_blocks_login_and_refresh(world):
    client, pair = sign_in("user@example.com")
    User.objects.filter(email="user@example.com").update(is_active=False)
    ended = client.get(reverse("invitation-list", kwargs={"company_id": world["c1"].pk}))
    assert ended.status_code == 401 and "WWW-Authenticate" in ended
    assert ended.json() == {"detail": "User is inactive", "code": "user_inactive"}
    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401
    assert login("user@example.com", PW).status_code == 401


def test_a_deleted_account_gets_a_clean_401(world):
    User.objects.create_user(email="loner@example.com", password=PW)  # no membership, so it can be deleted
    client, _ = sign_in("loner@example.com")
    User.objects.filter(email="loner@example.com").delete()
    ended = client.get(reverse("invitation-list", kwargs={"company_id": world["c1"].pk}))
    assert ended.status_code == 401 and "WWW-Authenticate" in ended
    assert ended.json() == {"detail": "User not found", "code": "user_not_found"}


def test_a_credentials_version_bump_ends_access_tokens_at_once(world):
    client, pair = sign_in("admin@example.com")
    assert listing(client, world["c1"]).status_code == 200
    sessions.revoke_all_sessions(world["admin"].user)
    ended = listing(client, world["c1"])
    assert ended.status_code == 401
    assert ended.json() == {"detail": "This session has ended. Sign in again.", "code": "token_revoked"}
    assert post("auth-refresh", {"refresh": pair["refresh"]}).status_code == 401
    fresh, _ = sign_in("admin@example.com")
    assert listing(fresh, world["c1"]).status_code == 200


def test_one_login_serves_every_workspace_the_account_belongs_to(world):
    admin = world["admin"].user
    second = CompanyMembership.objects.create(
        company=world["c2"], user=admin, status="active", access_level="user", joined_at=timezone.now())
    client, pair = sign_in("admin@example.com")
    # Same token, two workspaces, authority decided per request from the current membership there.
    assert listing(client, world["c1"]).status_code == 200  # Admin in c1
    assert listing(client, world["c2"]).status_code == 403  # plain User in c2: no team.invites
    assert len(User.objects.filter(email="admin@example.com")) == 1
    assert set(AccessToken(pair["access"]).payload) == {"token_type", "exp", "iat", "jti", "user_id", "cv", "sst"}


def test_a_membership_removed_after_login_takes_effect_on_the_next_request(world):
    from apps.access.services import set_membership_status

    client, _ = sign_in("admin2@example.com")
    assert listing(client, world["c1"]).status_code == 200
    set_membership_status(Actor.system(), world["admin2"], "removed")
    assert listing(client, world["c1"]).status_code == 404  # same token, no longer a member


def test_a_suspended_company_is_refused_for_a_valid_token(world):
    client, _ = sign_in("admin@example.com")
    type(world["c1"]).objects.filter(pk=world["c1"].pk).update(status="suspended")
    assert listing(client, world["c1"]).status_code == 403


# --- Stage 9 end to end: invitations with real sign-in -----------------------------------------------------------------


def test_an_existing_account_signs_in_and_accepts_an_invitation_to_a_second_workspace(world):
    invited_user = world["user"].user  # already a member of company one
    result = invitation_services.create_invitation(Actor.api(world["other_admin"]), world["c2"].pk, invited_user.email)
    anonymous = APIClient().post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert anonymous.status_code == 401 and anonymous.json()["code"] == "login_required"  # unchanged Stage 9 behaviour
    client, _ = sign_in(invited_user.email)
    accepted = client.post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert accepted.status_code == 201 and accepted.json()["status"] == "active"
    assert CompanyMembership.objects.filter(user=invited_user, status="active").count() == 2
    assert User.objects.filter(email=invited_user.email).count() == 1  # still one global identity


def test_signing_in_as_someone_else_cannot_accept_the_invitation(world):
    result = invitation_services.create_invitation(Actor.api(world["other_admin"]), world["c2"].pk, "someone@example.com")
    client, _ = sign_in("user@example.com")
    response = client.post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert response.status_code == 403 and response.json()["code"] == "email_mismatch"


def test_an_invited_new_account_signs_in(world, sent):
    """A new account is created through the emailed link (H1), which records the email as verified."""
    from apps.invitations.tests.helpers import emailed

    result = invitation_services.create_invitation(Actor.api(world["admin"]), world["c1"].pk, "fresh@example.com")
    with sent():
        response = APIClient().post(reverse("invitation-accept"),
                                    {"token": emailed(result), "password": "Sufficiently-long-9x"}, format="json")
    assert response.status_code == 201
    assert User.objects.get(email="fresh@example.com").email_verified_at is not None
    assert login("fresh@example.com", "Sufficiently-long-9x").status_code == 200


def test_an_invited_unverified_account_signs_in_without_verifying_its_email(world, sent):
    """Verification is never a login requirement: an unverified account joins with the copy link and signs in."""
    invited = User.objects.create_user(email="unverified.invitee@example.com", password="Sufficiently-long-9x")
    result = invitation_services.create_invitation(Actor.api(world["admin"]), world["c1"].pk, invited.email)
    access = tokens_for(invited.email, "Sufficiently-long-9x")["access"]
    with sent():
        response = bearer(access).post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert response.status_code == 201, response.content
    assert User.objects.get(pk=invited.pk).email_verified_at is None  # the copy link never verifies
    assert login(invited.email, "Sufficiently-long-9x").status_code == 200
