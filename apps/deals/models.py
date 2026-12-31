"""
Stage D2.2c-2 Phase 1: a lead's contract attempts ("deals").

A ``Deal`` belongs to one lead and one company. A lead may have several historical deals
(cancelled or closed), but at most ONE open deal at a time; the database enforces that with the
partial unique index ``deals_deal_one_open_per_lead`` [OWNER Q1]. The lead keeps its board and
stage; the deal type and the contract / listing figures live here [OWNER Q1, Q6].

Field applicability is decided by the deal type's STABLE key, never its label [OWNER Q6]:

* ``retail_listing``: ``listed_at``, ``listing_agreement_sent_on``, ``projected_fee``,
  ``scheduled_closing_date``; ``contract_price`` and ``contract_sent_on`` stay empty;
* any other key: ``contract_price``, ``contract_sent_on``, ``projected_fee``,
  ``scheduled_closing_date``; ``listed_at`` and ``listing_agreement_sent_on`` stay empty.

``deal_type_key`` is a copy of the type's key, carried by the composite foreign key
``(company_id, deal_type_id, deal_type_key) -> deal_settings_dealtype(company_id, id, key)``
(PostgreSQL, migration 0001), so the check above can see the key and a referenced type's key can
never change.

Preservation: deals are never deleted (ORM guard here, PROTECT on every relation, and the
PostgreSQL trigger ``deals_deal_guard``). Its company, lead and ``opened_at`` never change. Once a
deal is cancelled or closed, its status and closing timestamps no longer change. Its type, figures
and dates stay editable [LEO, D2.3b-1: DealType changes on open, cancelled and closed deals;
migration 0002 relaxed the trigger accordingly].

D2.3b-1 adds three independently stored fields [LEO]:

* ``buyer_price`` and ``revenue`` (the Dispositions figures; revenue is the assignment fee);
* ``under_contract_on``: the editable "Under contract date", a business DATE distinct from the
  immutable ``opened_at`` timestamp. The hand-off sets it to the company's local date of the
  opening [PROP]; migration 0002 backfills existing deals the same way.

Under MAO is calculated on read (``apps.leads.serializers``), never stored.

D2.3b-2 adds ``Expense`` rows (the Dispositions section's expense list) and the calculated
Profit; see ``Expense`` below.

Not implemented in Phase 1 [OWNER]: any API, the hand-off service that opens a deal, and any
re-contracting transition. The schema allows a new open deal after a cancelled one; no service
creates one until LEO's behaviour is confirmed.
"""

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company
from apps.deal_settings import deal_types as dt
from apps.deal_settings.models import DealType


class DealDeletionRefused(Exception):
    """Deals are history: they are cancelled or closed, never deleted."""


class _DealQuerySet(models.QuerySet):
    def delete(self):
        raise DealDeletionRefused("Deals are never deleted; cancel or close them instead.")


def _money():
    return models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)


_LISTING = Q(deal_type_key__in=sorted(dt.LISTING_KEYS))


class Deal(UUIDModel, TimeStampedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CANCELLED = "cancelled", "Cancelled"
        CLOSED = "closed", "Closed"

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey("leads.Lead", on_delete=models.PROTECT, related_name="deals")
    deal_type = models.ForeignKey(DealType, on_delete=models.PROTECT, related_name="+")
    deal_type_key = models.SlugField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)

    contract_price = _money()
    listed_at = _money()
    projected_fee = _money()
    scheduled_closing_date = models.DateField(null=True, blank=True)
    # D2.3b-1 [LEO]: the Dispositions figures and the editable Under contract date.
    buyer_price = _money()
    revenue = _money()
    under_contract_on = models.DateField(null=True, blank=True)
    contract_sent_on = models.DateField(null=True, blank=True)
    listing_agreement_sent_on = models.DateField(null=True, blank=True)

    opened_at = models.DateTimeField(default=timezone.now)
    # None for system / Django admin openings.
    opened_by = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    objects = _DealQuerySet.as_manager()

    class Meta:
        ordering = ["-opened_at"]
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="deals_deal_company_id_unique"),
            models.UniqueConstraint(
                fields=["lead"], condition=Q(status="open"), name="deals_deal_one_open_per_lead"
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="open", cancelled_at__isnull=True, closed_at__isnull=True)
                    | Q(status="cancelled", cancelled_at__isnull=False, closed_at__isnull=True)
                    | Q(status="closed", closed_at__isnull=False, cancelled_at__isnull=True)
                ),
                name="deals_deal_status_timestamps",
            ),
            models.CheckConstraint(
                condition=Q(cancelled_at__isnull=True) | Q(cancelled_at__gte=F("opened_at")),
                name="deals_deal_cancelled_after_opened",
            ),
            models.CheckConstraint(
                condition=Q(closed_at__isnull=True) | Q(closed_at__gte=F("opened_at")),
                name="deals_deal_closed_after_opened",
            ),
            models.CheckConstraint(
                condition=(
                    (_LISTING & Q(contract_price__isnull=True, contract_sent_on__isnull=True))
                    | (~_LISTING & Q(listed_at__isnull=True, listing_agreement_sent_on__isnull=True))
                ),
                name="deals_deal_fields_by_type",
            ),
            models.CheckConstraint(condition=Q(deal_type_key__gt=""), name="deals_deal_type_key_present"),
            models.CheckConstraint(
                condition=Q(contract_price__isnull=True) | Q(contract_price__gte=0),
                name="deals_deal_contract_price_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(listed_at__isnull=True) | Q(listed_at__gte=0),
                name="deals_deal_listed_at_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(projected_fee__isnull=True) | Q(projected_fee__gte=0),
                name="deals_deal_projected_fee_non_negative",
            ),
            # D2.3b-1 [PROP]: non-negative like the other deal figures (LEO's own rule is not observed).
            models.CheckConstraint(
                condition=Q(buyer_price__isnull=True) | Q(buyer_price__gte=0),
                name="deals_deal_buyer_price_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(revenue__isnull=True) | Q(revenue__gte=0),
                name="deals_deal_revenue_non_negative",
            ),
            models.CheckConstraint(condition=Q(version__gte=1), name="deals_deal_version_positive"),
        ]
        indexes = [
            models.Index(fields=["company", "lead", "opened_at"], name="deals_deal_lead_idx"),
            models.Index(fields=["company", "status"], name="deals_deal_status_idx"),
        ]

    def __str__(self):
        return f"{self.deal_type_key} ({self.status})"

    @property
    def is_listing(self):
        return self.deal_type_key in dt.LISTING_KEYS

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "deal_type", "opened_by")
        if self.deal_type_id is not None:
            self.deal_type_key = self.deal_type.key
        # A partial save that writes the type also writes its copied key, so they never diverge.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            names = set(update_fields)
            if names & {"deal_type", "deal_type_id"} and "deal_type_key" not in names:
                kwargs["update_fields"] = [*update_fields, "deal_type_key"]
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DealDeletionRefused("Deals are never deleted; cancel or close them instead.")


# --- D2.3b-2: deal expenses -------------------------------------------------------------------

# [LEO] the ten observed categories, in the Add form's order; the form defaults to Rehab.
EXPENSE_CATEGORIES = [
    ("rehab", "Rehab"),
    ("holding", "Holding"),
    ("acquisition", "Acquisition"),
    ("marketing", "Marketing"),
    ("dispo", "Dispo"),
    ("closing_costs", "Closing costs"),
    ("commission", "Commission"),
    ("buyer_credit", "Buyer credit"),
    ("seller_credit", "Seller credit"),
    ("other", "Other"),
]
EXPENSE_CATEGORY_KEYS = [key for key, _ in EXPENSE_CATEGORIES]
DEFAULT_EXPENSE_CATEGORY = "rehab"
EXPENSE_NOTE_MAX = 2000  # [PROP] LEO's limit is not observed


class Expense(UUIDModel, TimeStampedModel):
    """
    Stage D2.3b-2: one expense of a Deal [LEO: Category, Amount, optional Note; Edit and Delete per row;
    editable on open, cancelled and closed Deals]. No date, payee, paid status or attachment [LEO: none
    observed].

    * ``company`` always equals the Deal's company: ``check_same_company`` here and, on PostgreSQL, the
      composite foreign key ``(company_id, deal_id) -> deals_deal(company_id, id)`` (migration 0003);
    * an expense never moves to another Deal or company (trigger ``deals_expense_guard``);
    * expenses can be deleted [LEO: Delete]; a Deal never can, so ``PROTECT`` keeps its rows;
    * ``amount`` is stored as entered: the Closing costs and Commission percentage helpers are a
      client-side calculation; no percentage is stored [LEO: not observed as persisted];
    * ``version`` is the expense's optimistic-concurrency counter (edit / delete) [PROP].

    Profit is calculated on read, never stored (``apps.leads.serializers.deal_profit``).
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    deal = models.ForeignKey(Deal, on_delete=models.PROTECT, related_name="expenses", db_index=False)
    category = models.CharField(max_length=20, choices=EXPENSE_CATEGORIES, default=DEFAULT_EXPENSE_CATEGORY)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    note = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(category__in=EXPENSE_CATEGORY_KEYS), name="deals_expense_category_valid",
            ),
            # [PROP] like every other deal figure; LEO's own rule for negative amounts is not observed.
            models.CheckConstraint(condition=Q(amount__gte=0), name="deals_expense_amount_non_negative"),
            models.CheckConstraint(condition=Q(version__gte=1), name="deals_expense_version_positive"),
        ]
        indexes = [models.Index(fields=["deal", "created_at"], name="deals_expense_deal_idx")]

    def __str__(self):
        return f"{self.category} {self.amount}"

    def save(self, *args, **kwargs):
        check_same_company(self, "deal")
        super().save(*args, **kwargs)
