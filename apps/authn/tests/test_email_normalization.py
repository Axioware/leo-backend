"""One normalization and one uniqueness rule for every way an account can come to exist."""

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.managers import normalize_email
from apps.accounts.models import User
from apps.authn import services
from apps.authn.models import EmailToken, PendingRegistration

pytestmark = pytest.mark.django_db

VARIANTS = ["Case.Test@Example.COM", "  case.test@example.com  ", "CASE.TEST@EXAMPLE.COM", "ｃａｓｅ.test@example.com"]


def test_every_variant_normalizes_to_one_address():
    assert {normalize_email(v) for v in VARIANTS} == {"case.test@example.com"}


def test_the_manager_and_save_store_the_normalized_form_and_refuse_a_second_spelling():
    User.objects.create_user(email=VARIANTS[0], password="Sufficiently-long-9")
    assert User.objects.get().email == "case.test@example.com"
    for variant in VARIANTS[1:]:
        with pytest.raises(IntegrityError), transaction.atomic():
            User.objects.create_user(email=variant, password="Sufficiently-long-9")
    assert User.objects.count() == 1


def test_the_login_lookup_finds_the_account_from_any_spelling():
    User.objects.create_user(email=VARIANTS[0], password="Sufficiently-long-9")
    assert {User.objects.get_by_natural_key(v).pk for v in VARIANTS} == {User.objects.get().pk}


def test_resend_verification_finds_the_account_from_any_spelling(sent):
    from django.core import mail

    User.objects.create_user(email=VARIANTS[0], password="Sufficiently-long-9")
    for variant in VARIANTS:
        with sent():
            services.request_verification(variant)
    assert len(mail.outbox) == 3  # the per-address cap counts every spelling as the same address
    assert EmailToken.objects.filter(used_at__isnull=True).count() == 1


def test_registration_treats_every_spelling_as_the_same_address(settings, sent, catalog):
    settings.SELF_REGISTRATION_ENABLED = True
    for variant in VARIANTS:
        with sent():
            services.request_registration(variant)
    assert list(PendingRegistration.objects.filter(used_at__isnull=True).values_list("email", flat=True)) == ["case.test@example.com"]
    User.objects.create_user(email="Other@example.com", password="Sufficiently-long-9")
    services.request_registration("OTHER@example.com")
    assert PendingRegistration.objects.filter(email="other@example.com").count() == 0


def test_an_invitation_accepts_under_the_same_normalization(ivt, sent):
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services

    result = invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, VARIANTS[3])
    assert result.invitation.email == "case.test@example.com"
    from apps.invitations.tests.helpers import emailed

    membership = invitation_services.accept_invitation(emailed(result), password="Sufficiently-long-9x")
    assert membership.user.email == "case.test@example.com"
    with pytest.raises(Exception):
        invitation_services.create_invitation(Actor.api(ivt["admin"]), ivt["c1"].pk, VARIANTS[0])  # already a member
