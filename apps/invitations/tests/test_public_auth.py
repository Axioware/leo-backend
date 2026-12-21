"""
The public invitation endpoints and the Authorization header (Stage 10 integration audit).

Preview and send-link never authenticate: any header, valid or not, is ignored. Acceptance
authenticates optionally: a valid access token makes the caller that user; a missing, malformed,
expired, revoked or otherwise invalid one makes the caller anonymous (never anyone else), and the
acceptance rules then apply as for any anonymous caller: an existing account must sign in, and
only the emailed link can create an account.
"""

import json

import pytest
from django.core import mail
from django.urls import reverse
from rest_framework.test import APIClient

from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import CompanyMembership, User
from apps.authn import sessions
from apps.invitations.models import Invitation

from .helpers import emailed, invite

pytestmark = pytest.mark.django_db

PASSWORD = "Sufficiently-long-9x"


@pytest.fixture
def sent(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


def body(response):
    return json.loads(response.content) if response.content else None


def with_header(value):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=value)
    return client


def revoked_client(user):
    client = jwt_client(user)  # minted with the current credentials version...
    sessions.revoke_all_sessions(user)  # ...which this bumps: the token is now revoked
    return client


def deactivated_client(user):
    client = jwt_client(user)
    User.objects.filter(pk=user.pk).update(is_active=False)
    return client


BAD_HEADERS = {
    "garbage": lambda ivt: with_header("Bearer not.a.real.token"),
    "malformed": lambda ivt: with_header("Bearer"),
    "wrong_scheme": lambda ivt: with_header("Basic dXNlcjpwYXNz"),
    "too_many_parts": lambda ivt: with_header("Bearer a b c"),
    "expired": lambda ivt: jwt_client(ivt["user"].user, expired=True),
    "revoked": lambda ivt: revoked_client(ivt["user"].user),
    "deactivated_user": lambda ivt: deactivated_client(ivt["user"].user),
}


# --- preview and send-link ignore the header ------------------------------------------------------


@pytest.mark.parametrize("kind", [*BAD_HEADERS, "valid"])
def test_preview_answers_whatever_the_header(ivt, kind):
    result = invite(ivt, email="p@example.com")
    client = jwt_client(ivt["user"].user) if kind == "valid" else BAD_HEADERS[kind](ivt)
    r = client.post(reverse("invitation-preview"), {"token": result.token}, format="json")
    assert r.status_code == 200, r.content
    assert body(r)["email"] == "p@example.com" and body(r)["next_step"] == "confirm_email"


@pytest.mark.parametrize("kind", [*BAD_HEADERS, "valid"])
def test_send_link_answers_whatever_the_header(ivt, sent, kind):
    result = invite(ivt, email="s@example.com")
    client = jwt_client(ivt["user"].user) if kind == "valid" else BAD_HEADERS[kind](ivt)
    mail.outbox.clear()
    with sent():
        r = client.post(reverse("invitation-send-link"), {"token": result.token}, format="json")
    assert r.status_code == 202, r.content
    assert [m.to for m in mail.outbox] == [["s@example.com"]]  # only ever the invited address


# --- acceptance: a bad header is anonymous -------------------------------------------------------------


@pytest.mark.parametrize("kind", list(BAD_HEADERS))
def test_a_bad_header_lets_a_new_invitee_accept_anonymously_with_the_emailed_link(ivt, kind):
    result = invite(ivt, email="fresh@example.com")
    r = BAD_HEADERS[kind](ivt).post(
        reverse("invitation-accept"), {"token": emailed(result), "password": PASSWORD}, format="json"
    )
    assert r.status_code == 201, r.content
    assert User.objects.get(email="fresh@example.com").check_password(PASSWORD)


@pytest.mark.parametrize("kind", list(BAD_HEADERS))
def test_a_bad_header_never_lets_the_copy_link_create_an_account(ivt, kind):
    result = invite(ivt, email="victim@example.com")
    r = BAD_HEADERS[kind](ivt).post(
        reverse("invitation-accept"), {"token": result.token, "password": PASSWORD}, format="json"
    )
    assert (r.status_code, body(r)["code"]) == (403, "email_confirmation_required")
    assert not User.objects.filter(email="victim@example.com").exists()


@pytest.mark.parametrize("kind", ["expired", "revoked", "deactivated_user"])
def test_an_invalid_token_of_the_invited_account_does_not_sign_it_in(ivt, kind):
    """The invitation is for ivt["user"]'s own address: their dead token must not act for them."""
    user = ivt["user"].user
    result = invite(ivt, email="target@example.com")
    Invitation.objects.filter(pk=result.invitation.pk).update(email=user.email)
    r = BAD_HEADERS[kind](ivt).post(reverse("invitation-accept"), {"token": result.token}, format="json")
    # Anonymous, and an account exists for the address: sign in first.
    assert (r.status_code, body(r)["code"]) == (401, "login_required")


@pytest.mark.parametrize("kind", ["expired", "revoked", "garbage"])
def test_an_invalid_token_of_another_account_is_not_an_email_mismatch(ivt, kind):
    """Anonymous, not 'signed in as someone else': no hint about the bad token's account."""
    result = invite(ivt, email="fresh@example.com")
    r = BAD_HEADERS[kind](ivt).post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert (r.status_code, body(r)["code"]) == (403, "email_confirmation_required")


# --- acceptance: a valid header is the signed-in user ----------------------------------------------------


def test_a_valid_token_of_the_invited_account_accepts_with_the_copy_link(ivt):
    user = ivt["other"].user  # company two's member
    result = invite(ivt, email=user.email)
    r = jwt_client(user).post(reverse("invitation-accept"), {"token": result.token}, format="json")
    assert r.status_code == 201, r.content
    assert CompanyMembership.objects.filter(user=user, company=ivt["c1"], status="active").exists()


def test_a_valid_token_of_another_account_is_an_email_mismatch(ivt):
    result = invite(ivt, email="invited@example.com")
    for token in (result.token, emailed(result)):
        r = jwt_client(ivt["user"].user).post(reverse("invitation-accept"), {"token": token}, format="json")
        assert (r.status_code, body(r)["code"]) == (403, "email_mismatch")
    assert not User.objects.filter(email="invited@example.com").exists()


def test_an_existing_account_without_a_header_must_still_sign_in(ivt):
    user = ivt["other"].user
    result = invite(ivt, email=user.email)
    for token in (result.token, emailed(result)):
        r = APIClient().post(reverse("invitation-accept"), {"token": token, "password": PASSWORD}, format="json")
        assert (r.status_code, body(r)["code"]) == (401, "login_required")
    assert not CompanyMembership.objects.filter(user=user, company=ivt["c1"]).exists()


def test_the_schema_marks_acceptance_sign_in_as_optional_and_the_others_as_public():
    from drf_spectacular.generators import SchemaGenerator

    paths = SchemaGenerator().get_schema(request=None, public=True)["paths"]
    accept = paths["/api/v1/invitations/accept/"]["post"]["security"]
    assert {"jwtAuth": []} in accept and {} in accept
    for path in ("/api/v1/invitations/preview/", "/api/v1/invitations/send-link/"):
        assert paths[path]["post"].get("security", [{}]) in ([{}], [])
