"""
Stage 10 Step 8, H1: a copied invitation link must not let anyone but the owner of the
invited mailbox establish the invitee's account.

Two links per invitation: the COPY link (shown once to the inviter) and the EMAILED link
(only ever sent to the invited address). Only the emailed link can create an account; the
copy link lets the owner of an existing account (signed in, same email) join. Send-link
emails a fresh emailed link to the invited address for a holder of either link.
"""

import json
import re
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog
from apps.access.tests.drf_support import client_for, jwt_client
from apps.accounts.models import CompanyMembership, User
from apps.invitations import services, tokens
from apps.invitations.models import Invitation

from .helpers import api, emailed, invite, refused

pytestmark = pytest.mark.django_db

PASSWORD = "Sufficiently-long-9x"
LINK_SENT = {"detail": "If this invitation is still open, a link was sent to the invited email address."}


@pytest.fixture
def sent(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


def body(response):
    return json.loads(response.content) if response.content else None


def public(name, **data):
    return APIClient().post(reverse(name), data, format="json")


def mailed_token(message):
    return re.search(r"token=([A-Za-z0-9_-]+)", message.body).group(1)


def counts():
    return User.objects.count(), CompanyMembership.objects.count(), AccessChangeLog.objects.count()


def stored(result):
    return Invitation.objects.get(pk=result.invitation.pk)


# --- the copy link cannot create an account -----------------------------------------------------


def test_the_copy_link_cannot_create_the_invitees_account(ivt):
    result = invite(ivt, email="victim@example.com")
    before = counts()
    code = refused(lambda: services.accept_invitation(result.token, password=PASSWORD), AccessDenied)
    assert code == "email_confirmation_required"
    assert counts() == before
    assert not User.objects.filter(email="victim@example.com").exists()
    assert stored(result).state == "pending"


def test_the_inviter_who_copied_the_link_cannot_claim_the_account_over_the_api(ivt, sent):
    """The H1 attack end to end: the inviter takes the link from the create response."""
    admin = client_for(ivt["admin"].user)
    with sent():
        r = admin.post(reverse("invitation-list", kwargs={"company_id": ivt["c1"].pk}),
                       {"email": "victim@example.com"}, format="json")
    copied = body(r)["invite_url"].split("token=")[1]
    before = counts()
    attempt = public("invitation-accept", token=copied, password=PASSWORD, first_name="Mallory")
    assert (attempt.status_code, body(attempt)["code"]) == (403, "email_confirmation_required")
    assert "victim@example.com" not in attempt.content.decode()
    assert counts() == before
    # Asking for the link only sends it to the victim's mailbox.
    mail.outbox.clear()
    with sent():
        assert public("invitation-send-link", token=copied).status_code == 202
    (message,) = mail.outbox
    assert message.to == ["victim@example.com"]
    assert copied not in message.body


def test_the_copy_link_still_lets_the_owner_of_an_existing_account_join(ivt):
    user = ivt["other"].user  # company two's member
    result = invite(ivt, email=user.email)
    assert services.accept_invitation(result.token, user=user).status == "active"


def test_an_existing_account_must_sign_in_whichever_link_is_used(ivt):
    user = ivt["other"].user
    password_hash = User.objects.get(pk=user.pk).password
    result = invite(ivt, email=user.email)
    for token in (result.token, emailed(result)):
        assert refused(lambda: services.accept_invitation(token, password=PASSWORD), AccessDenied) == "login_required"
    assert User.objects.get(pk=user.pk).password == password_hash  # the account's password is never touched
    assert not CompanyMembership.objects.filter(user=user, company=ivt["c1"]).exists()


def test_a_signed_in_stranger_is_refused_with_either_link(ivt):
    result = invite(ivt, email="invited@example.com")
    stranger = ivt["user"].user
    for token in (result.token, emailed(result)):
        assert refused(lambda: services.accept_invitation(token, user=stranger), AccessDenied) == "email_mismatch"


def test_the_emailed_link_creates_the_account(ivt):
    result = invite(ivt, email="real@example.com")
    membership = services.accept_invitation(emailed(result), password=PASSWORD, first_name="Rea")
    user = User.objects.get(email="real@example.com")
    assert membership.user_id == user.pk and user.check_password(PASSWORD) and user.first_name == "Rea"
    assert user.email_verified_at is not None


def test_one_acceptance_ends_both_links(ivt):
    result = invite(ivt, email="once@example.com")
    mailed = emailed(result)
    services.accept_invitation(mailed, password=PASSWORD)
    user = User.objects.get(email="once@example.com")
    for token in (mailed, result.token):
        assert refused(lambda: services.accept_invitation(token, user=user), AccessValidationError) == "invitation_used"


def test_revoking_ends_the_emailed_link(ivt):
    result = invite(ivt, email="gone@example.com")
    mailed = emailed(result)
    services.revoke_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    assert refused(lambda: services.accept_invitation(mailed, password=PASSWORD)) == "invitation_revoked"
    assert refused(lambda: services.preview_invitation(mailed)) == "invitation_revoked"


def test_an_expired_emailed_link_is_refused(ivt):
    result = invite(ivt, email="late@example.com")
    mailed = emailed(result)
    Invitation.objects.filter(pk=result.invitation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert refused(lambda: services.accept_invitation(mailed, password=PASSWORD)) == "invitation_expired"


def test_an_emailed_link_replaced_between_lookup_and_lock_is_dead(ivt, monkeypatch):
    """The row is found before it is locked; a send-link in between must still win."""
    result = invite(ivt, email="race@example.com")
    mailed = emailed(result)
    real = services._lock_company

    def lock_after_a_send_link(company_id):
        monkeypatch.setattr(services, "_lock_company", real)
        Invitation.objects.filter(pk=result.invitation.pk).update(email_token_digest="2" * 64)
        return real(company_id)

    monkeypatch.setattr(services, "_lock_company", lock_after_a_send_link)
    assert refused(lambda: services.accept_invitation(mailed, password=PASSWORD), AccessValidationError) == "invitation_not_found"
    assert not User.objects.filter(email="race@example.com").exists()


def test_each_token_is_recognised_as_its_own_link(ivt):
    result = invite(ivt, email="col@example.com")
    mailed = emailed(result)
    assert services._find(result.token)[2] == services.COPY
    assert services._find(mailed)[2] == services.EMAILED


# --- the emailed token never leaves the mailbox ------------------------------------------------------


def test_the_emailed_token_is_in_no_api_response(ivt, sent):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    with sent():
        created = admin.post(reverse("invitation-list", kwargs={"company_id": c1.pk}),
                             {"email": "secret@example.com"}, format="json")
    invitation_id = body(created)["id"]
    with sent():
        resent = admin.post(reverse("invitation-resend", kwargs={"company_id": c1.pk, "invitation_id": invitation_id}))
    emailed_tokens = [mailed_token(m) for m in mail.outbox]
    assert len(emailed_tokens) == 2
    row = Invitation.objects.get(pk=invitation_id)
    responses = [
        created, resent,
        admin.get(reverse("invitation-list", kwargs={"company_id": c1.pk})),
        admin.get(reverse("invitation-detail", kwargs={"company_id": c1.pk, "invitation_id": invitation_id})),
        public("invitation-preview", token=emailed_tokens[1]),
        public("invitation-send-link", token=emailed_tokens[1]),
    ]
    for response in responses:
        text = response.content.decode()
        for token in emailed_tokens:
            assert token not in text
        assert row.email_token_digest not in text and "email_token" not in text


def test_neither_token_is_logged_when_the_mail_fails(ivt, sent, monkeypatch, caplog):
    captured = []

    def boom(*args, **kwargs):
        captured.append(kwargs["message"])
        raise OSError("smtp down for secret@example.com")

    monkeypatch.setattr(services, "send_mail", boom)
    with caplog.at_level("DEBUG"), sent():
        result = invite(ivt, email="secret@example.com")
    with caplog.at_level("DEBUG"), sent():
        services.send_invitation_link(result.token)
    mailed = [re.search(r"token=([A-Za-z0-9_-]+)", text).group(1) for text in captured]
    assert len(mailed) == 2
    for secret in (result.token, *mailed, stored(result).email_token_digest, stored(result).token_digest):
        assert secret not in caplog.text
    assert "secret@example.com" not in caplog.text


def test_the_copy_token_is_not_in_the_result_repr(ivt):
    result = invite(ivt)
    assert result.token not in repr(result)


# --- preview next_step -------------------------------------------------------------------------------


def test_preview_says_what_to_do_next(ivt):
    fresh = invite(ivt, email="fresh@example.com")
    assert services.preview_invitation(fresh.token).next_step == "confirm_email"
    assert services.preview_invitation(emailed(fresh)).next_step == "create_account"
    existing = invite(ivt, email=ivt["other"].user.email)
    assert services.preview_invitation(existing.token).next_step == "sign_in"
    assert services.preview_invitation(emailed(existing)).next_step == "sign_in"
    assert services.preview_invitation(fresh.token).user_exists is False


def test_preview_over_the_api_carries_next_step(ivt):
    result = invite(ivt, email="api@example.com")
    r = public("invitation-preview", token=result.token)
    assert r.status_code == 200 and body(r)["next_step"] == "confirm_email"
    assert body(r)["user_exists"] is False


def test_preview_is_still_one_statement_for_either_link(ivt, django_assert_num_queries):
    result = invite(ivt, email="q@example.com")
    mailed = emailed(result)
    for token in (result.token, mailed):
        with django_assert_num_queries(2):  # the invitation (with its company), then whether an account exists
            services.preview_invitation(token)


# --- send-link -----------------------------------------------------------------------------------


def test_send_link_with_the_copy_link_emails_a_fresh_link_to_the_invited_address(ivt, sent):
    result = invite(ivt, email="who@example.com")
    before = stored(result)
    with sent():
        r = public("invitation-send-link", token=result.token)
    assert (r.status_code, body(r)) == (202, LINK_SENT)
    assert r["Cache-Control"] == "no-store"
    (message,) = mail.outbox
    assert message.to == ["who@example.com"]
    after = stored(result)
    assert after.email_token_digest != before.email_token_digest
    assert after.token_digest == before.token_digest  # the copy link still works
    assert after.expires_at == before.expires_at  # not a resend: the expiry is the inviter's call
    assert after.invited_by_id == before.invited_by_id and after.email_sent_at is not None
    membership = services.accept_invitation(mailed_token(message), password=PASSWORD)
    assert membership.status == "active"


def test_send_link_with_the_emailed_link_works_and_kills_the_previous_one(ivt, sent):
    result = invite(ivt, email="again@example.com")
    previous = emailed(result)
    with sent():
        services.send_invitation_link(previous)
    (message,) = mail.outbox
    assert refused(lambda: services.preview_invitation(previous)) == "invitation_not_found"
    assert services.preview_invitation(mailed_token(message)).next_step == "create_account"
    assert services.preview_invitation(result.token).email == "again@example.com"


@pytest.mark.parametrize("case", ["unknown", "garbage", "used", "revoked", "expired", "state_expired", "suspended", "resent"])
def test_send_link_answers_the_same_and_sends_nothing_when_there_is_nothing_to_send(ivt, sent, case):
    result = invite(ivt, email="none@example.com")
    token = result.token
    if case == "unknown":
        token = tokens.new_token()[0]
    elif case == "garbage":
        token = "garbage"
    elif case == "used":
        services.accept_invitation(emailed(result), password=PASSWORD)
    elif case == "revoked":
        services.revoke_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    elif case == "expired":
        Invitation.objects.filter(pk=result.invitation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    elif case == "state_expired":
        Invitation.objects.filter(pk=result.invitation.pk).update(state="expired")
    elif case == "suspended":
        ivt["c1"].status = "suspended"
        ivt["c1"].save()
    elif case == "resent":
        services.resend_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    before = stored(result).email_token_digest
    mail.outbox.clear()
    with sent():
        r = public("invitation-send-link", token=token)
    assert (r.status_code, body(r)) == (202, LINK_SENT)
    assert mail.outbox == []
    assert stored(result).email_token_digest == before


def test_a_send_link_whose_link_was_replaced_between_lookup_and_lock_sends_nothing(ivt, sent, monkeypatch):
    """Found by digest before the lock; a resend in between must win, and nothing is emailed."""
    result = invite(ivt, email="window@example.com")
    real = services._lock_company

    def lock_after_a_resend(company_id):
        monkeypatch.setattr(services, "_lock_company", real)
        Invitation.objects.filter(pk=result.invitation.pk).update(
            token_digest="0" * 64, email_token_digest="1" * 64
        )
        return real(company_id)

    monkeypatch.setattr(services, "_lock_company", lock_after_a_resend)
    mail.outbox.clear()
    with sent():
        services.send_invitation_link(result.token)
    assert mail.outbox == []
    assert stored(result).email_token_digest == "1" * 64


def test_send_link_is_limited_per_invitation(ivt, sent, settings):
    assert settings.INVITATION_LINK_EMAILS_PER_HOUR == 3
    result = invite(ivt, email="cap@example.com")
    with sent():
        for _ in range(5):
            services.send_invitation_link(result.token)
    assert len(mail.outbox) == 3
    other = invite(ivt, email="other.cap@example.com")  # a separate budget
    with sent():
        services.send_invitation_link(other.token)
    assert len(mail.outbox) == 4


def test_send_link_is_throttled_per_client(ivt, monkeypatch):
    assert ScopedRateThrottle.THROTTLE_RATES["invitation_send_link"] == "5/hour"
    monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {"invitation_send_link": "2/hour"})
    codes = [public("invitation-send-link", token="nothing").status_code for _ in range(4)]
    assert codes == [202, 202, 429, 429]


def test_send_link_takes_the_token_only_in_the_body(ivt):
    result = invite(ivt)
    assert APIClient().get(f"{reverse('invitation-send-link')}?token={result.token}").status_code == 405
    assert public("invitation-send-link").status_code == 400
    assert public("invitation-send-link", token="a" * (tokens.MAX_TOKEN_LENGTH + 1)).status_code == 400


def test_send_link_needs_no_sign_in_and_ignores_one(ivt, sent):
    result = invite(ivt, email="anyone@example.com")
    with sent():
        r = jwt_client(ivt["user"].user).post(reverse("invitation-send-link"), {"token": result.token}, format="json")
    assert r.status_code == 202
    assert [m.to for m in mail.outbox] == [["anyone@example.com"]]


# --- invitations made before the emailed link existed -----------------------------------------------------


def legacy(ivt, email):
    result = invite(ivt, email=email)
    Invitation.objects.filter(pk=result.invitation.pk).update(email_token_digest=None)
    return result


def test_a_legacy_invitation_behaves_as_a_copy_link(ivt):
    result = legacy(ivt, "old@example.com")
    assert services.preview_invitation(result.token).next_step == "confirm_email"
    assert refused(lambda: services.accept_invitation(result.token, password=PASSWORD), AccessDenied) == "email_confirmation_required"
    assert not User.objects.filter(email="old@example.com").exists()


def test_a_legacy_invitation_gets_an_emailed_link_through_send_link(ivt, sent):
    result = legacy(ivt, "old@example.com")
    with sent():
        services.send_invitation_link(result.token)
    (message,) = mail.outbox
    assert stored(result).email_token_digest is not None
    assert services.accept_invitation(mailed_token(message), password=PASSWORD).status == "active"


def test_a_legacy_invitation_gets_an_emailed_link_through_resend(ivt, sent):
    result = legacy(ivt, "old@example.com")
    with sent():
        new = services.resend_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    (message,) = mail.outbox
    assert stored(result).email_token_digest is not None and new.token not in message.body
    assert services.accept_invitation(mailed_token(message), password=PASSWORD).status == "active"


def test_a_legacy_invitation_still_lets_an_existing_account_join(ivt):
    user = ivt["other"].user
    result = legacy(ivt, user.email)
    assert services.accept_invitation(result.token, user=user).status == "active"


def test_many_legacy_invitations_can_coexist(ivt):
    """NULL is not a duplicate in a unique column."""
    legacy(ivt, "a@example.com")
    legacy(ivt, "b@example.com")
    assert Invitation.objects.filter(email_token_digest__isnull=True).count() == 2


# --- the invitee's names (D5) ---------------------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("first_name", "Bad\x00name"), ("first_name", "Line\nbreak"), ("first_name", "Rtl\u202eoverride"),
    ("last_name", "Tab\tbed"), ("last_name", "x" * 151), ("first_name", "a\u2028b"),
])
def test_names_follow_the_profile_rule(ivt, field, value):
    result = invite(ivt, email="named@example.com")
    before = counts()
    code = refused(lambda: services.accept_invitation(emailed(result), password=PASSWORD, **{field: value}), AccessValidationError)
    assert code == f"invalid_{field}"
    assert counts() == before and stored(result).state == "pending"


def test_a_bad_name_is_a_400_over_the_api(ivt):
    result = invite(ivt, email="named@example.com")
    r = public("invitation-accept", token=emailed(result), password=PASSWORD, last_name="a\u202eb")
    assert (r.status_code, body(r)["code"]) == (400, "invalid_last_name")


def test_names_are_trimmed_and_optional(ivt):
    result = invite(ivt, email="named@example.com")
    services.accept_invitation(emailed(result), password=PASSWORD, first_name="  Ana ", last_name="")
    user = User.objects.get(email="named@example.com")
    assert (user.first_name, user.last_name) == ("Ana", "")
