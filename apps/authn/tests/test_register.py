import logging
from datetime import timedelta

import pytest
from django.contrib.auth import authenticate
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.access.models import AccessChangeLog
from apps.accounts.models import Company, CompanyMembership, User
from apps.authn import services
from apps.authn.exceptions import AuthError
from apps.authn.models import EmailToken, PendingRegistration
from apps.common import tokens

pytestmark = pytest.mark.django_db

PASSWORD = "Sufficiently-long-9x"


@pytest.fixture(autouse=True)
def _catalog(catalog):  # noqa: F811
    return catalog


@pytest.fixture
def enabled(settings):
    settings.SELF_REGISTRATION_ENABLED = True


def request_link(email="new@example.com"):
    return APIClient().post(reverse("auth-register"), {"email": email}, format="json")


def complete(token, **overrides):
    data = {"token": token, "password": PASSWORD, "workspace_name": "Acme Homes", "first_name": "Ann", "last_name": "Lee"}
    data.update(overrides)
    return APIClient().post(reverse("auth-register-complete"), data, format="json")


def emailed_token(message=None):
    message = message or mail.outbox[-1]
    return message.body.split("token=")[1].split()[0]


def requested(sent, email="new@example.com"):
    with sent():
        response = request_link(email)
    assert response.status_code == 202
    return emailed_token()


def world_counts():
    """Everything an account or workspace would leave behind."""
    return (User.objects.count(), Company.objects.count(), CompanyMembership.objects.count(),
            AccessChangeLog.objects.count())


# --- off by default ---------------------------------------------------------------------------------------


def test_registration_is_off_unless_explicitly_enabled():
    from django.conf import settings as live

    assert live.SELF_REGISTRATION_ENABLED is False


@pytest.mark.parametrize("name", ["auth-register", "auth-register-complete"])
def test_when_off_both_endpoints_are_a_plain_404_with_no_side_effects(name):
    for payload in ({}, {"email": "new@example.com"}, {"token": "x" * 43, "password": PASSWORD, "workspace_name": "A"}):
        response = APIClient().post(reverse(name), payload, format="json")
        assert response.status_code == 404 and response.json() == {"detail": "Not found."}
    assert world_counts() == (0, 0, 0, 0) and PendingRegistration.objects.count() == 0 and mail.outbox == []


def test_the_services_refuse_too_when_off():
    for call in (lambda: services.request_registration("a@example.com"),
                 lambda: services.complete_registration("x" * 43, PASSWORD, workspace_name="A")):
        with pytest.raises(AuthError) as caught:
            call()
        assert caught.value.code == "registration_disabled"
    assert PendingRegistration.objects.count() == 0


# --- step 1: the request creates nothing but a link ----------------------------------------------------------


def test_a_request_creates_no_account_company_membership_or_audit_entry(enabled, sent):
    with sent():
        response = request_link()
    assert response.status_code == 202 and response.json() == {"detail": services.GENERIC_RESPONSE}
    assert response["Cache-Control"] == "no-store"
    assert world_counts() == (0, 0, 0, 0)
    assert PendingRegistration.objects.count() == 1 and EmailToken.objects.count() == 0
    assert [m.to for m in mail.outbox] == [["new@example.com"]]


def test_the_link_is_digest_only_single_live_and_24_hours(enabled, sent):
    token = requested(sent)
    row = PendingRegistration.objects.get()
    assert row.token_digest == tokens.digest(token) != token and token not in str(list(PendingRegistration.objects.values()))
    assert abs(row.expires_at - (timezone.now() + timedelta(hours=24))) < timedelta(seconds=30)


def test_the_requester_cannot_sign_in_to_anything_so_a_stranger_gets_nothing(enabled, sent):
    requested(sent, "victim@example.com")
    assert authenticate(username="victim@example.com", password=PASSWORD) is None
    assert not User.objects.filter(email="victim@example.com").exists()


def test_an_address_that_already_has_an_account_gets_the_same_answer_and_nothing_else(enabled, svc, sent):
    with sent():
        known = request_link("admin@example.com")  # an existing account
    with sent():
        unknown = request_link("nobody@example.com")
    assert (known.status_code, known.json(), known["Cache-Control"]) == (unknown.status_code, unknown.json(), unknown["Cache-Control"])
    assert [m.to for m in mail.outbox] == [["nobody@example.com"]]  # nothing sent, nothing stored for the known one
    assert list(PendingRegistration.objects.values_list("email", flat=True)) == ["nobody@example.com"]
    admin = User.objects.get(email="admin@example.com")
    assert admin.check_password("pw-12345!x")  # the existing account is untouched


def test_the_address_is_normalized_like_every_other_path(enabled, svc, sent):
    with sent():
        request_link("  ADMIN@Example.COM ")  # an existing account, different capitalization
    assert PendingRegistration.objects.count() == 0 and mail.outbox == []
    with sent():
        request_link("  New.Person@Example.COM ")
    assert PendingRegistration.objects.get().email == "new.person@example.com"


def test_a_newer_request_retires_the_older_link(enabled, sent):
    first = requested(sent)
    second = requested(sent)
    assert complete(first).json()["code"] == "token_used"
    assert complete(second).status_code == 201


def test_one_address_gets_at_most_three_requests_an_hour_and_nobody_can_tell(enabled, sent):
    answers = set()
    for _ in range(5):
        with sent():
            response = request_link()
        answers.add((response.status_code, repr(response.json())))
    assert len(mail.outbox) == 3 and len(answers) == 1


def test_the_client_is_throttled_across_addresses(enabled):
    for n in range(10):
        assert request_link(f"p{n}@example.com").status_code == 202
    assert request_link("p11@example.com").status_code == 429


def test_a_malformed_address_is_a_plain_400(enabled):
    assert request_link("not-an-email").status_code == 400 and PendingRegistration.objects.count() == 0


def test_a_mail_failure_logs_the_type_only_and_the_link_stays_valid_in_the_database(enabled, sent, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise OSError("refused recipient new@example.com")

    monkeypatch.setattr(services, "send_mail", boom)
    with caplog.at_level(logging.ERROR), sent():
        assert request_link().status_code == 202
    assert "OSError" in caplog.text and "new@example.com" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


# --- step 2: the holder of the link creates everything -------------------------------------------------------


def test_completing_creates_a_verified_account_and_its_own_new_workspace(enabled, sent):
    token = requested(sent)
    response = complete(token)
    assert response.status_code == 201 and response["Cache-Control"] == "no-store"
    user = User.objects.get(email="new@example.com")
    assert user.email_verified_at is not None and user.check_password(PASSWORD)
    assert (user.first_name, user.last_name, user.is_staff, user.is_superuser, user.is_active) == ("Ann", "Lee", False, False, True)
    company = Company.objects.get()
    assert (company.name, company.slug, company.status) == ("Acme Homes", "acme-homes", "trial")
    membership = CompanyMembership.objects.get()
    assert (membership.company_id, membership.user_id, membership.status, membership.access_level) == (
        company.pk, user.pk, "active", "admin")
    assert response.json() == {"email_verified": True, "company_id": str(company.pk), "membership_id": str(membership.pk)}
    kinds = list(AccessChangeLog.objects.filter(target=membership).order_by("sequence").values_list("kind", flat=True))
    assert kinds == ["created", "access_level", "status"]
    assert PendingRegistration.objects.get().used_at is not None
    assert authenticate(username="new@example.com", password=PASSWORD) is not None


def test_the_password_is_whatever_the_link_holder_chooses_not_the_requester(enabled, sent):
    token = requested(sent)  # the requester only ever supplied an address
    complete(token, password="The-owner-chose-this-1")
    assert authenticate(username="new@example.com", password="The-owner-chose-this-1") is not None
    assert authenticate(username="new@example.com", password=PASSWORD) is None


def test_a_link_works_once(enabled, sent):
    token = requested(sent)
    assert complete(token).status_code == 201
    again = complete(token, workspace_name="Second")
    assert again.status_code == 410 and again.json()["code"] == "token_used"
    assert (Company.objects.count(), User.objects.count()) == (1, 1)


def test_an_expired_link_creates_nothing(enabled, sent):
    token = requested(sent)
    PendingRegistration.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = complete(token)
    assert response.status_code == 410 and response.json()["code"] == "token_expired"
    assert world_counts() == (0, 0, 0, 0)


@pytest.mark.parametrize("token", ["", "nope", "é" * 43, "a" * 129, "a" * 43])
def test_unknown_or_malformed_links_are_400(enabled, token):
    assert complete(token).status_code == 400
    assert world_counts() == (0, 0, 0, 0)


def test_a_verification_or_reset_link_cannot_complete_a_registration(enabled, person):
    other = services.issue_token(person, EmailToken.Purpose.PASSWORD_RESET)
    assert complete(other.token).status_code == 400 and Company.objects.count() == 0


@pytest.mark.parametrize("override, code", [
    ({"password": "short"}, "invalid_password"), ({"password": "password1234"}, "invalid_password"),
    ({"password": "new@example.com"}, "invalid_password"),
    ({"workspace_name": "   "}, None), ({"timezone": "Mars/Olympus"}, "invalid_timezone"),
    ({"first_name": "x" * 151}, None),
])
def test_bad_input_creates_nothing_and_does_not_spend_the_link(enabled, sent, override, code):
    token = requested(sent)
    response = complete(token, **override)
    assert response.status_code == 400
    if code:
        assert response.json()["code"] == code
    assert world_counts() == (0, 0, 0, 0)
    assert PendingRegistration.objects.get().used_at is None
    assert complete(token).status_code == 201  # the same link still works with good input


# --- names: the profile's rule (Stage 10 integration audit) ------------------------------------------------


@pytest.mark.parametrize("field, value", [
    ("first_name", "Bad\x00name"), ("first_name", "Line\nbreak"), ("first_name", "Rtl\u202eoverride"),
    ("first_name", "a\u2028b"), ("last_name", "Tab\tbed"), ("last_name", "Bidi\u2066isolate"),
    ("last_name", "Escape\x1b[31m"),
])
def test_a_bad_name_is_refused_and_creates_nothing(enabled, sent, field, value):
    token = requested(sent)
    response = complete(token, **{field: value})
    assert response.status_code == 400
    # A NUL byte is already refused by the API field (DRF); everything else by the name rule.
    assert response.json().get("code") == f"invalid_{field}" or field in response.json()
    assert world_counts() == (0, 0, 0, 0)  # no account, workspace, membership or audit row
    assert PendingRegistration.objects.get().used_at is None  # the link is not spent
    assert complete(token).status_code == 201


def test_names_are_trimmed_and_optional(enabled, sent):
    token = requested(sent)
    assert complete(token, first_name="  Ann  ", last_name="").status_code == 201
    user = User.objects.get(email="new@example.com")
    assert (user.first_name, user.last_name) == ("Ann", "")


def test_names_at_the_150_character_limit_are_kept_whole(enabled, sent):
    token = requested(sent)
    first, last = "F" * 150, "L" * 150
    assert complete(token, first_name=first, last_name=last).status_code == 201
    user = User.objects.get(email="new@example.com")
    assert (user.first_name, user.last_name) == (first, last)


def test_a_name_over_the_limit_is_refused_not_truncated(enabled, sent):
    from apps.authn import services
    from apps.authn.exceptions import AuthError

    token = requested(sent)
    for field in ("first_name", "last_name"):
        for value in ("x" * 151, "Bad\x00name"):  # the service refuses too, below the API field
            with pytest.raises(AuthError) as refused:
                services.complete_registration(token, PASSWORD, workspace_name="Acme", **{field: value})
            assert refused.value.code == f"invalid_{field}"
    assert world_counts() == (0, 0, 0, 0)


def test_unicode_names_are_normalized_like_the_profile(enabled, sent):
    token = requested(sent)
    assert complete(token, first_name="Jose\u0301").status_code == 201  # e + combining accent
    assert User.objects.get(email="new@example.com").first_name == "Jos\u00e9"  # NFC


def test_an_account_created_meanwhile_wins_and_the_link_is_not_spent(enabled, sent):
    token = requested(sent)
    User.objects.create_user(email="new@example.com", password="Someone-elses-pw-1")  # e.g. via an invitation
    response = complete(token)
    assert response.status_code == 409 and response.json()["code"] == "account_exists"
    assert (User.objects.count(), Company.objects.count()) == (1, 0)
    assert User.objects.get().check_password("Someone-elses-pw-1")
    assert PendingRegistration.objects.get().used_at is None


@pytest.mark.parametrize("failing", ["provision_workspace"])
def test_a_failure_after_the_account_is_created_rolls_everything_back(enabled, sent, monkeypatch, failing):
    token = requested(sent)

    def boom(*args, **kwargs):
        raise RuntimeError("step failed")

    monkeypatch.setattr(services, failing, boom)
    with pytest.raises(RuntimeError):
        services.complete_registration(token, PASSWORD, workspace_name="Acme")
    assert world_counts() == (0, 0, 0, 0)
    assert PendingRegistration.objects.get().used_at is None


def test_completing_never_touches_an_existing_workspace(enabled, svc, sent):
    before = list(CompanyMembership.objects.filter(company=svc["c1"]).values_list("pk", "status", "access_level"))
    token = requested(sent)
    complete(token, workspace_name="Alpha")  # same name as an existing workspace
    assert Company.objects.count() == 3
    new = CompanyMembership.objects.get(user__email="new@example.com")
    assert new.company_id not in (svc["c1"].pk, svc["c2"].pk) and new.company.slug == "alpha-2"
    assert list(CompanyMembership.objects.filter(company=svc["c1"]).values_list("pk", "status", "access_level")) == before


def test_registration_does_not_change_invitation_behaviour(ivt, sent):
    """
    An invited new account is created through the invitation, never a pending registration, and
    may sign in. Since Step 8 (H1) it is created only through the emailed link, which proves the
    mailbox and so records the email as verified.
    """
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services
    from apps.invitations.tests.helpers import emailed

    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, "invitee@example.com")
    with sent():
        invitation_services.accept_invitation(emailed(result), password=PASSWORD)
    invited = User.objects.get(email="invitee@example.com")
    assert invited.email_verified_at is not None
    assert authenticate(username="invitee@example.com", password=PASSWORD) is not None
    assert PendingRegistration.objects.count() == 0
