"""
Stage L1a: where leads come from: Channel -> Vendor -> Source (LEO "Settings, Pipelines,
Channels & Vendors").

LEO (spec-confirmed): a vendor is created under a channel picked from a fixed list (or "Other,
type what it is..."), "there is no separate step to add a channel", vendors can be deactivated
and moved to another channel, and a vendor has sources (example: a UTM rule "utm_source contains
a value"; the spec also mentions source lists). So a Channel row is created only when a vendor
first needs it (``CHANNEL_OPTIONS`` is the list LEO offers); no channel is seeded.

Unverified: whether vendor or channel names must be unique; the full source rule language (only
the example parameter/operator/value shape is known); what a "list" source holds. Lead intake,
vendor phone lines and webhooks come in later phases.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower, Trim

from apps.accounts.models import Company
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company

# The channel dropdown of LEO's "Add a vendor" card, in LEO's order (spec-confirmed). "Other, type
# what it is..." lets the team name a channel of its own.
CHANNEL_OPTIONS = (
    "Google Ads", "Meta", "PPL", "SEO/Organic", "TikTok", "Billboard", "Radio", "TV", "Cold Call",
    "Direct Mail", "Door Knocking", "SMS", "Joint Venture", "On-Market/Realtor", "Referral",
    "Wholesaler", "Other",
)


class Channel(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    name = models.CharField(max_length=100)
    is_custom = models.BooleanField(default=False)  # typed in, not one of CHANNEL_OPTIONS

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(Lower("name"), "company", name="sources_channel_company_name_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="sources_channel_company_id_unique"),
            models.CheckConstraint(condition=Q(name=Trim("name")) & Q(name__gt=""), name="sources_channel_name_trimmed"),
        ]

    def __str__(self):
        return self.name


class Vendor(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, related_name="vendors", db_index=False)
    name = models.CharField(max_length=150)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="sources_vendor_company_id_unique"),
            models.CheckConstraint(condition=Q(name=Trim("name")) & Q(name__gt=""), name="sources_vendor_name_trimmed"),
        ]
        indexes = [models.Index(fields=["company", "channel"], name="sources_vendor_channel_idx")]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        check_same_company(self, "channel")
        super().save(*args, **kwargs)


class Source(UUIDModel, TimeStampedModel):
    class Kind(models.TextChoices):
        UTM_RULE = "utm_rule", "UTM rule"
        LIST = "list", "List"  # mentioned by the spec; contents unverified

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="sources", db_index=False)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.UTM_RULE)
    # A UTM rule, as in the spec's example "utm_source contains <value>". Unverified beyond that.
    rule_parameter = models.CharField(max_length=40, blank=True, default="")
    rule_operator = models.CharField(max_length=20, blank=True, default="")
    rule_value = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="sources_source_company_id_unique"),
            models.CheckConstraint(condition=Q(kind__in=["utm_rule", "list"]), name="sources_source_kind_valid"),
            models.CheckConstraint(condition=Q(name=Trim("name")) & Q(name__gt=""), name="sources_source_name_trimmed"),
        ]
        indexes = [models.Index(fields=["company", "vendor"], name="sources_source_vendor_idx")]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        check_same_company(self, "vendor")
        super().save(*args, **kwargs)
