"""Stage L1a: contacts and contact points keep the typed value, derive the match value and stay in one company."""

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.accounts.models import Company
from apps.contacts.models import Contact, ContactPoint

pytestmark = pytest.mark.django_db


@pytest.fixture
def companies():
    return Company.objects.create(name="Alpha", slug="alpha"), Company.objects.create(name="Beta", slug="beta")


def test_point_keeps_typed_value_and_derives_normalized(companies):
    c1, _ = companies
    contact = Contact.objects.create(company=c1, first_name="Pat")
    point = ContactPoint.objects.create(contact=contact, kind="phone", value="  (312) 555-0142 ")
    assert point.company_id == c1.pk
    assert point.value == "(312) 555-0142"
    assert point.normalized_value == "+13125550142"
    ext = ContactPoint.objects.create(contact=contact, kind="phone", value="312 555 0142 x9")
    assert ext.value == "312 555 0142 x9" and ext.normalized_value is None


def test_email_point_normalises_case(companies):
    c1, _ = companies
    contact = Contact.objects.create(company=c1, first_name="Pat")
    point = ContactPoint.objects.create(contact=contact, kind="email", value="Pat@Example.com")
    assert point.value == "Pat@Example.com" and point.normalized_value == "pat@example.com"


def test_point_refuses_another_companys_contact(companies):
    c1, c2 = companies
    contact = Contact.objects.create(company=c1, first_name="Pat")
    with pytest.raises(ValidationError) as err:
        ContactPoint.objects.create(company=c2, contact=contact, kind="phone", value="3125550142")
    assert err.value.code == "cross_company"


def test_one_primary_per_kind_and_no_repeated_number(companies):
    c1, _ = companies
    contact = Contact.objects.create(company=c1, first_name="Pat")
    ContactPoint.objects.create(contact=contact, kind="phone", value="3125550142", is_primary=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        ContactPoint.objects.create(contact=contact, kind="phone", value="3125550143", is_primary=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        ContactPoint.objects.create(contact=contact, kind="phone", value="(312) 555-0142")
    # Two numbers that do not normalise never collide.
    ContactPoint.objects.create(contact=contact, kind="phone", value="555-0101")
    ContactPoint.objects.create(contact=contact, kind="phone", value="555-0102")


def test_contact_needs_a_name_and_a_known_kind(companies):
    c1, _ = companies
    with pytest.raises(IntegrityError), transaction.atomic():
        Contact.objects.create(company=c1)
    Contact.objects.create(company=c1, company_name="Title Co", kind="title_company")
    with pytest.raises(IntegrityError), transaction.atomic():
        Contact.objects.create(company=c1, first_name="X", kind="landlord")


# --- L1b-4a.1: naming rule and version ------------------------------------------------------


@pytest.mark.parametrize("names", [
    {"first_name": "Robin"},
    {"last_name": "Lee"},
    {"first_name": "Robin", "last_name": "Lee"},
    {"last_name": "Lee", "company_name": "Lee Holdings"},
])
def test_a_person_may_have_a_first_name_a_last_name_or_both(companies, names):
    c1, _ = companies
    assert Contact.objects.create(company=c1, **names).version == 1


@pytest.mark.parametrize("kind", ["title_company", "attorney"])
def test_organisation_only_records_are_allowed_for_title_and_attorney(companies, kind):
    c1, _ = companies
    assert Contact.objects.create(company=c1, kind=kind, company_name="Acme").display_name == "Acme"


@pytest.mark.parametrize("kind", ["seller", "buyer", "realtor", "photographer", "repairs", "jv", "other", "spam", "unknown"])
def test_organisation_only_records_are_refused_for_other_kinds(companies, kind):
    c1, _ = companies
    with pytest.raises(IntegrityError), transaction.atomic():
        Contact.objects.create(company=c1, kind=kind, company_name="Acme")


def test_a_completely_unnamed_person_is_refused_whatever_the_kind(companies):
    c1, _ = companies
    for kind in ("seller", "title_company", "attorney"):
        with pytest.raises(IntegrityError), transaction.atomic():
            Contact.objects.create(company=c1, kind=kind)


def test_contact_version_must_be_positive(companies):
    c1, _ = companies
    contact = Contact.objects.create(company=c1, first_name="Pat")
    with pytest.raises(IntegrityError), transaction.atomic():
        Contact.objects.filter(pk=contact.pk).update(version=0)


def test_naming_rule_is_shared_by_model_and_migration():
    from importlib import import_module

    from apps.contacts.models import COMPANY_ONLY_KINDS

    migration = import_module("apps.contacts.migrations.0002_contact_version_and_naming_rule")
    assert migration.COMPANY_ONLY_KINDS == [k.value for k in COMPANY_ONLY_KINDS]
