"""
Stage L1a: people and organisations, and their phone numbers and email addresses.

One Contact table serves LEO's Seller Contacts and its Operation Database (spec-confirmed kinds:
Buyers, Title Cos, Attorneys, Realtors, Photographers, Repairs, JV, Other, Spam, Unknown). A lead
links several contacts (``leads.LeadContact``); a contact has several phones and emails, each with
a phone type and its own do-not-disturb switch (spec-confirmed).

Every reference stays in one company: ``save()`` refuses a mismatch and the migration adds
composite foreign keys so PostgreSQL refuses it too. ``value`` is what was typed, never altered;
``normalized_value`` is derived (``phones.normalize_phone`` / ``normalize_email``) and is None when
it cannot be determined, so such a number is stored but never matched as a duplicate.

Unverified: whether LEO requires a first name for non-seller contacts (here: a first name OR an
organisation name), the list of phone types (free text here), and the Operation Database extras
(rank, website, county, buy box, favourites), which come with the buyers phase.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Trim

from apps.accounts.models import Company
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company

from .phones import normalize_email, normalize_phone


class ContactKind(models.TextChoices):
    SELLER = "seller", "Seller"
    BUYER = "buyer", "Buyer"
    TITLE_COMPANY = "title_company", "Title Co"
    ATTORNEY = "attorney", "Attorney"
    REALTOR = "realtor", "Realtor"
    PHOTOGRAPHER = "photographer", "Photographer"
    REPAIRS = "repairs", "Repairs"
    JV = "jv", "JV"
    OTHER = "other", "Other"
    SPAM = "spam", "Spam"
    UNKNOWN = "unknown", "Unknown"


class Contact(UUIDModel, TimeStampedModel):
    Kind = ContactKind

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.SELLER)
    first_name = models.CharField(max_length=100, blank=True, default="")
    last_name = models.CharField(max_length=100, blank=True, default="")
    company_name = models.CharField(max_length=150, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    deleted_at = models.DateTimeField(null=True, blank=True)  # soft deletion (implementation decision)

    class Meta:
        ordering = ["last_name", "first_name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="contacts_contact_company_id_unique"),
            models.CheckConstraint(condition=Q(kind__in=ContactKind.values), name="contacts_contact_kind_valid"),
            models.CheckConstraint(
                condition=Q(first_name=Trim("first_name"), last_name=Trim("last_name"), company_name=Trim("company_name")),
                name="contacts_contact_names_trimmed",
            ),
            models.CheckConstraint(
                condition=~Q(first_name="") | ~Q(company_name=""), name="contacts_contact_has_a_name",
            ),
        ]
        indexes = [models.Index(fields=["company", "kind"], name="contacts_contact_kind_idx")]

    def __str__(self):
        return self.display_name

    @property
    def display_name(self):
        return " ".join(p for p in (self.first_name, self.last_name) if p) or self.company_name


class ContactPoint(UUIDModel, TimeStampedModel):
    class Kind(models.TextChoices):
        PHONE = "phone", "Phone"
        EMAIL = "email", "Email"

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="points", db_index=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    value = models.CharField(max_length=254)  # as entered (trimmed), never rewritten
    normalized_value = models.CharField(max_length=254, null=True, blank=True)
    label = models.CharField(max_length=30, blank=True, default="")  # phone type; values unverified
    is_primary = models.BooleanField(default=False)
    do_not_disturb = models.BooleanField(default=False)  # per number (spec-confirmed)

    class Meta:
        ordering = ["-is_primary", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="contacts_point_company_id_unique"),
            models.CheckConstraint(condition=Q(kind__in=["phone", "email"]), name="contacts_point_kind_valid"),
            models.CheckConstraint(condition=Q(value=Trim("value")) & Q(value__gt=""), name="contacts_point_value_trimmed"),
            models.UniqueConstraint(
                fields=["contact", "kind"], condition=Q(is_primary=True), name="contacts_point_one_primary",
            ),
            models.UniqueConstraint(
                fields=["contact", "kind", "normalized_value"], condition=Q(normalized_value__isnull=False),
                name="contacts_point_no_repeat",
            ),
        ]
        indexes = [models.Index(fields=["company", "kind", "normalized_value"], name="contacts_point_match_idx")]

    def __str__(self):
        return f"{self.kind} {self.value}"

    def save(self, *args, **kwargs):
        check_same_company(self, "contact")
        self.value = self.value.strip()
        self.normalized_value = (normalize_phone if self.kind == self.Kind.PHONE else normalize_email)(self.value)
        super().save(*args, **kwargs)
