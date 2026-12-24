"""
Stage L1a: the lead record and what hangs off it.

ONE LEAD IS THE WHOLE OPPORTUNITY ("deal") CARD, through its whole life on Sales and Operations
boards (approved decision 1; in LEO the lead record has a Deal panel, tags are "on N deals" and a
duplicate phone "offers to open the deal"). There is no separate Deal model.

  Lead               number, board + stage, temperature, vendor/source/channel, money figures
  Property           one real-estate property: address, facts, tax/value, owner and loan figures
  PropertyLien       the property's liens (type, amount)
  LeadContact        a person on a lead: role, side, label, order; at most one primary per lead
  LeadProperty       a property on a lead; exactly one primary per lead
  LeadSeat           who holds each seat on the lead (constants.SEAT_ROLES), one person per seat
  LeadStageHistory   every stage the lead entered (append-only)
  LeadEvent          the lead's activity timeline / audit trail (append-only)
  LeadNote           team notes
  Tag, LeadTag       the company's lead tags
  LeadAttribution    ad attribution of a web or vendor lead (the LEO webhook's UTM and click ids)
  LeadCounter        the company's next lead number; also the lock that serialises duplicate checks

TENANCY. Every table has ``company``. Every reference between tenant tables is ALSO covered by a
composite foreign key ``(company_id, x_id) -> x(company_id, id)`` added by the migration, so
PostgreSQL refuses a row that mixes companies, and ``save()`` refuses it before that. The lead's
board and stage are covered together: ``(company_id, board_id, stage_id) -> stage(company_id,
board_id, id)``, so the stage is always on the lead's board.

Deletion is soft (``deleted_at``): an implementation decision, not verified LEO behaviour.
LeadStageHistory and LeadEvent are append-only (ORM guards here, a PostgreSQL trigger in the
migration).
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower, Trim

from apps.access import actors
from apps.access.models import AppendOnlyViolation
from apps.accounts.models import Company, CompanyMembership, User
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company
from apps.contacts.models import Contact
from apps.pipelines.models import Board, Stage
from apps.sources.models import Channel, Source, Vendor

from . import constants as c


def _money(**kwargs):
    return models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True, **kwargs)


def _non_negative(prefix, *fields):
    return [
        models.CheckConstraint(condition=Q(**{f"{f}__isnull": True}) | Q(**{f"{f}__gte": 0}), name=f"{prefix}_{f}_non_negative")
        for f in fields
    ]


class _AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AppendOnlyViolation(f"{self.model.__name__} is append-only.")

    def bulk_update(self, *args, **kwargs):
        raise AppendOnlyViolation(f"{self.model.__name__} is append-only.")

    def delete(self):
        raise AppendOnlyViolation(f"{self.model.__name__} is append-only.")

    delete.queryset_only = True


class _Identity(models.Model):
    """Who did it: the AccessChangeLog identity rules (api: a member; admin: member or operator; system: nobody)."""

    actor = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    operator = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    source = models.CharField(max_length=20, choices=[(actors.API, "API"), (actors.DJANGO_ADMIN, "Django admin"), (actors.SYSTEM, "System")])

    class Meta:
        abstract = True

    @staticmethod
    def identity_constraints(prefix):
        return [
            models.CheckConstraint(
                condition=Q(source__in=[actors.API, actors.DJANGO_ADMIN, actors.SYSTEM]), name=f"{prefix}_source_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(source="api", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=True, operator__isnull=False)
                    | Q(source="system", actor__isnull=True, operator__isnull=True)
                ),
                name=f"{prefix}_identity_valid",
            ),
        ]

    def set_actor(self, actor):
        self.source = actor.source
        self.actor_id = actor.membership_id
        self.operator_id = actor.user_id


# --- the lead -------------------------------------------------------------------------------


class Lead(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    number = models.PositiveIntegerField()  # per company, from LeadCounter; never reused
    board = models.ForeignKey(Board, on_delete=models.PROTECT, related_name="+", db_index=False)
    stage = models.ForeignKey(Stage, on_delete=models.PROTECT, related_name="+", db_index=False)
    stage_entered_at = models.DateTimeField()
    temperature = models.CharField(max_length=10, choices=c.TEMPERATURES, blank=True, default="")
    # Attribution (Channel -> Vendor -> Source). The channel is the vendor's channel when the lead
    # arrived; a vendor can later move to another channel (LEO "Change channel"). Whether LEO's
    # reports follow the move is not verified.
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    source = models.ForeignKey(Source, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    # "Deal numbers" card (spec-confirmed figure names). Contract-phase figures (contract price,
    # fee, profit, buyer price) and the offer history arrive with the Operations phase.
    asking_price = _money()
    last_offer = _money()
    arv = _money()
    cash_mao = _money()
    rehab_estimate = _money()
    novation_mao = _money()
    list_price = _money()
    # Who created the lead through the API (None for system intake). Attribution only: it is not a
    # seat and never changes with seat changes. The own-scope rule counts it (scope.CREATOR_IS_OWNER).
    created_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False,
    )
    version = models.PositiveIntegerField(default=1)  # optimistic concurrency for edits (L1b)
    archived_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)  # soft deletion (implementation decision)

    class Meta:
        ordering = ["-created_at", "-number"]
        constraints = [
            models.UniqueConstraint(fields=["company", "number"], name="leads_lead_company_number_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="leads_lead_company_id_unique"),
            models.CheckConstraint(condition=Q(number__gte=1), name="leads_lead_number_positive"),
            models.CheckConstraint(condition=Q(temperature__in=["", c.HOT, c.WARM, c.COLD]), name="leads_lead_temperature_valid"),
            models.CheckConstraint(condition=Q(version__gte=1), name="leads_lead_version_positive"),
            *_non_negative("leads_lead", *c.MONEY_FIELDS),
        ]
        indexes = [
            models.Index(fields=["company", "board", "stage"], name="leads_lead_board_stage_idx"),
            models.Index(fields=["company", "created_at"], name="leads_lead_created_idx"),
            models.Index(fields=["company", "vendor"], name="leads_lead_vendor_idx"),
            models.Index(fields=["company", "created_by"], name="leads_lead_created_by_idx"),
            # D2.0 Kanban: column counts, the first-50 window and the Newest-first keyset pages of
            # the board's live leads (not archived, not deleted). Partial, so archived and deleted
            # leads cost it nothing; leads_lead_board_stage_idx stays for every other reader.
            models.Index(
                fields=["company", "board", "stage", "-created_at", "-number"],
                condition=Q(archived_at__isnull=True, deleted_at__isnull=True),
                name="leads_lead_board_live_idx",
            ),
        ]

    def __str__(self):
        return f"lead {self.number}"

    def save(self, *args, **kwargs):
        check_same_company(self, "board", "stage", "channel", "vendor", "source", "created_by")
        if self.stage_id is not None and self.stage.board_id != self.board_id:
            raise ValidationError("The stage is not on the lead's board.", code="stage_not_on_board")
        super().save(*args, **kwargs)


class Property(UUIDModel, TimeStampedModel):
    """
    A property (spec "Property" and "Owner and liens" cards). Field names follow the spec's labels.
    Unverified: units of ``lot_size`` (stored as entered, no unit) and the value lists of
    ``property_type`` (LEO "home type"), garage, heating, cooling, roof, construction and
    occupancy, which are free text here.
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    street_address = models.CharField(max_length=255, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=50, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    county = models.CharField(max_length=100, blank=True, default="")
    subdivision = models.CharField(max_length=150, blank=True, default="")
    parcel_number = models.CharField(max_length=100, blank=True, default="")
    property_type = models.CharField(max_length=60, blank=True, default="")
    bedrooms = models.PositiveSmallIntegerField(null=True, blank=True)
    bathrooms = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    living_area_sqft = models.PositiveIntegerField(null=True, blank=True)
    lot_size = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    units = models.PositiveSmallIntegerField(null=True, blank=True)
    stories = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    year_built = models.PositiveSmallIntegerField(null=True, blank=True)
    garage = models.CharField(max_length=60, blank=True, default="")
    heating = models.CharField(max_length=60, blank=True, default="")
    cooling = models.CharField(max_length=60, blank=True, default="")
    roof = models.CharField(max_length=60, blank=True, default="")
    construction = models.CharField(max_length=60, blank=True, default="")
    estimated_value = _money()
    assessed_value = _money()
    annual_tax = _money()
    last_sale_price = _money()
    last_sale_date = models.DateField(null=True, blank=True)
    # Owner and liens card.
    owner_name = models.CharField(max_length=200, blank=True, default="")
    mailing_address = models.CharField(max_length=255, blank=True, default="")
    occupancy = models.CharField(max_length=40, blank=True, default="")
    loan_balance = _money()
    interest_rate = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    estimated_equity = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # may be negative
    payoff_amount = _money()

    class Meta:
        verbose_name_plural = "properties"
        constraints = [
            models.UniqueConstraint(fields=["company", "id"], name="leads_property_company_id_unique"),
            *_non_negative(
                "leads_property", "bathrooms", "lot_size", "stories", "estimated_value", "assessed_value",
                "annual_tax", "last_sale_price", "loan_balance", "interest_rate", "payoff_amount",
            ),
        ]
        indexes = [models.Index(fields=["company", "postal_code"], name="leads_property_postal_idx")]

    def __str__(self):
        return self.street_address or f"property {self.pk}"

    @property
    def one_line_address(self):
        return ", ".join(p for p in (self.street_address, self.city, " ".join(q for q in (self.state, self.postal_code) if q)) if p)


class PropertyLien(UUIDModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    property = models.ForeignKey(Property, on_delete=models.PROTECT, related_name="liens", db_index=False)
    lien_type = models.CharField(max_length=60)  # values unverified
    amount = _money()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [*_non_negative("leads_lien", "amount")]
        indexes = [models.Index(fields=["property"], name="leads_lien_property_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "property")
        super().save(*args, **kwargs)


# --- links ----------------------------------------------------------------------------------


class LeadContact(UUIDModel):
    """
    One person (``Contact``, shared across deals) on one deal: the deal-specific part. A person holds
    one role per deal (unique lead + contact); several people may share a role; at most one link per
    deal is primary (partial unique index). "Exactly one primary on a deal that has contacts" is kept
    by the services in ``leads.contacts`` (the primary cannot be removed, only replaced); legacy deals
    without a primary are left as they are (no invented primary).
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="contact_links", db_index=False)
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="lead_links", db_index=False)
    role = models.CharField(max_length=20, choices=c.CONTACT_ROLES, default=c.SELLER)
    side = models.CharField(max_length=10, choices=c.CONTACT_SIDES, blank=True, default="")  # "" = not set
    label = models.CharField(max_length=c.LABEL_MAX, blank=True, default="")
    is_primary = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_primary", "position", "created_at"]
        constraints = [
            models.UniqueConstraint(fields=["lead", "contact"], name="leads_lc_lead_contact_unique"),
            models.UniqueConstraint(fields=["lead"], condition=Q(is_primary=True), name="leads_lc_one_primary"),
            models.CheckConstraint(condition=Q(role__in=list(c.CONTACT_ROLE_VALUES)), name="leads_lc_role_valid"),
            models.CheckConstraint(condition=Q(side__in=["", *c.CONTACT_SIDE_VALUES]), name="leads_lc_side_valid"),
            models.CheckConstraint(
                condition=Q(side="") | Q(role__in=list(c.ROLES_WITH_SIDE)), name="leads_lc_side_only_for_roles",
            ),
            models.CheckConstraint(condition=Q(label=Trim("label")), name="leads_lc_label_trimmed"),
        ]
        indexes = [models.Index(fields=["contact"], name="leads_lc_contact_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "contact")
        super().save(*args, **kwargs)


class LeadProperty(UUIDModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="property_links", db_index=False)
    property = models.ForeignKey(Property, on_delete=models.PROTECT, related_name="lead_links", db_index=False)
    is_primary = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "lead properties"
        ordering = ["-is_primary", "position", "created_at"]
        constraints = [
            models.UniqueConstraint(fields=["lead", "property"], name="leads_lp_lead_property_unique"),
            models.UniqueConstraint(fields=["lead"], condition=Q(is_primary=True), name="leads_lp_one_primary"),
        ]
        indexes = [models.Index(fields=["property"], name="leads_lp_property_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "property")
        super().save(*args, **kwargs)


class LeadSeat(UUIDModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="seats", db_index=False)
    role = models.CharField(max_length=20, choices=c.SEAT_ROLES)
    membership = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, related_name="lead_seats", db_index=False)
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["role"]
        constraints = [
            models.UniqueConstraint(fields=["lead", "role"], name="leads_seat_lead_role_unique"),
            models.CheckConstraint(condition=Q(role__in=c.SEAT_ROLE_VALUES), name="leads_seat_role_valid"),
        ]
        indexes = [models.Index(fields=["membership", "role"], name="leads_seat_member_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "membership")
        super().save(*args, **kwargs)


# --- history and activity (append-only) -----------------------------------------------------


class LeadStageHistory(UUIDModel, _Identity):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="stage_history", db_index=False)
    board = models.ForeignKey(Board, on_delete=models.PROTECT, related_name="+", db_index=False)
    from_stage = models.ForeignKey(Stage, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    to_stage = models.ForeignKey(Stage, on_delete=models.PROTECT, related_name="+", db_index=False)
    reason = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = _AppendOnlyQuerySet.as_manager()

    class Meta:
        verbose_name_plural = "lead stage history"
        ordering = ["created_at", "id"]
        constraints = _Identity.identity_constraints("leads_history")
        indexes = [models.Index(fields=["lead", "created_at"], name="leads_history_lead_idx")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyViolation("LeadStageHistory is append-only.")
        check_same_company(self, "lead", "board", "from_stage", "to_stage", "actor")
        super().save(*args, **kwargs)


class LeadEvent(UUIDModel, _Identity):
    """One entry of the lead's activity timeline and audit trail. ``data``: a small JSON snapshot of the change."""

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="events", db_index=False)
    kind = models.CharField(max_length=40)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = _AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = _Identity.identity_constraints("leads_event")
        indexes = [models.Index(fields=["lead", "created_at"], name="leads_event_lead_idx")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyViolation("LeadEvent is append-only.")
        check_same_company(self, "lead", "actor")
        super().save(*args, **kwargs)


class LeadNote(UUIDModel, TimeStampedModel):
    """Team notes (L1b writes them). Mentions and rich text formatting are not modelled yet."""

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="notes", db_index=False)
    author = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False)
    body = models.TextField()
    pinned = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-pinned", "-created_at"]
        constraints = [models.CheckConstraint(condition=~Q(body=""), name="leads_note_body_not_empty")]
        indexes = [models.Index(fields=["lead", "created_at"], name="leads_note_lead_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "author")
        super().save(*args, **kwargs)


class Tag(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    name = models.CharField(max_length=60)
    color = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(Lower("name"), "company", name="leads_tag_company_name_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="leads_tag_company_id_unique"),
            models.CheckConstraint(condition=Q(name=Trim("name")) & Q(name__gt=""), name="leads_tag_name_trimmed"),
        ]

    def __str__(self):
        return self.name


class LeadTag(UUIDModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name="tag_links", db_index=False)
    tag = models.ForeignKey(Tag, on_delete=models.PROTECT, related_name="lead_links", db_index=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lead", "tag"], name="leads_leadtag_unique")]
        indexes = [models.Index(fields=["tag"], name="leads_leadtag_tag_idx")]

    def save(self, *args, **kwargs):
        check_same_company(self, "lead", "tag")
        super().save(*args, **kwargs)


class LeadAttribution(UUIDModel):
    """
    Ad attribution of a lead (LEO "ad attribution", admin only), with the tracking keys of LEO's
    documented website lead-form payload. Written by lead intake (a later phase).
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    lead = models.OneToOneField(Lead, on_delete=models.PROTECT, related_name="attribution")
    utm_source = models.CharField(max_length=255, blank=True, default="")
    utm_medium = models.CharField(max_length=255, blank=True, default="")
    utm_campaign = models.CharField(max_length=255, blank=True, default="")
    utm_term = models.CharField(max_length=255, blank=True, default="")
    utm_content = models.CharField(max_length=255, blank=True, default="")
    utm_campaign_name = models.CharField(max_length=255, blank=True, default="")
    utm_adcopy = models.CharField(max_length=255, blank=True, default="")
    utm_adgroup = models.CharField(max_length=255, blank=True, default="")
    utm_adgroup_id = models.CharField(max_length=255, blank=True, default="")
    utm_ad = models.CharField(max_length=255, blank=True, default="")
    utm_matchtype = models.CharField(max_length=255, blank=True, default="")
    utm_device = models.CharField(max_length=255, blank=True, default="")
    utm_bid = models.CharField(max_length=255, blank=True, default="")
    utm_acct = models.CharField(max_length=255, blank=True, default="")
    gclid = models.CharField(max_length=255, blank=True, default="")
    wbraid = models.CharField(max_length=255, blank=True, default="")
    gbraid = models.CharField(max_length=255, blank=True, default="")
    fbclid = models.CharField(max_length=255, blank=True, default="")
    fbp = models.CharField(max_length=255, blank=True, default="")
    fbc = models.CharField(max_length=255, blank=True, default="")
    referrer = models.CharField(max_length=2048, blank=True, default="")
    landing_page = models.CharField(max_length=2048, blank=True, default="")
    page_url = models.CharField(max_length=2048, blank=True, default="")
    received_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        check_same_company(self, "lead")
        super().save(*args, **kwargs)


class LeadCounter(models.Model):
    """
    The company's next lead number. Lead creation locks this row (FOR UPDATE) before anything
    else, which also serialises the duplicate-phone check: every writer that can attach a phone
    number to a lead must take this lock first.
    """

    company = models.OneToOneField(Company, on_delete=models.PROTECT, primary_key=True, related_name="+")
    next_number = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(next_number__gte=1), name="leads_counter_positive")]
