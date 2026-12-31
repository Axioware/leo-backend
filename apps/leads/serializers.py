"""Stage L1a: request and response shapes of the lead endpoints."""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.common.drf import CompanyScopedRelatedField, CompanyScopedSerializerMixin
from apps.contacts.models import Contact, ContactPoint
from apps.deals.models import DEFAULT_EXPENSE_CATEGORY, EXPENSE_CATEGORIES, EXPENSE_NOTE_MAX, Deal
from apps.sources.models import Source, Vendor

from apps.deal_settings import deal_types as dt

from . import constants as c
from .deal_editing import pick_current
from .deal_expenses import expenses_total, profit
from .models import Lead, LeadContact, LeadNote, LeadProperty, LeadSeat, LeadTag, Property, Tag
from .services import ADD_PROPERTY


def _trimmed(max_length, required=False):
    return serializers.CharField(max_length=max_length, required=required, allow_blank=not required, trim_whitespace=True)


class LeadCreateSerializer(CompanyScopedSerializerMixin, serializers.Serializer):
    first_name = _trimmed(100, required=True)
    last_name = _trimmed(100)
    phone = _trimmed(254)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)
    street_address = _trimmed(255)
    city = _trimmed(100)
    state = _trimmed(50)
    postal_code = _trimmed(20)
    vendor = CompanyScopedRelatedField(queryset=Vendor.objects.all(), required=False, allow_null=True)
    assign_to = serializers.UUIDField(required=False, allow_null=True)
    asking_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    on_duplicate = serializers.ChoiceField(choices=[ADD_PROPERTY], required=False)
    duplicate_lead = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if ("on_duplicate" in attrs) != ("duplicate_lead" in attrs):
            raise serializers.ValidationError("on_duplicate and duplicate_lead go together.", code="invalid_request")
        return attrs


# --- responses ------------------------------------------------------------------------------


class _Ref(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class _KeyedRef(_Ref):
    key = serializers.CharField()


class ContactPointSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContactPoint
        fields = ["id", "kind", "value", "label", "is_primary", "do_not_disturb"]


class ContactSerializer(serializers.ModelSerializer):
    """The shared person. ``version`` is what person-level edits send back as expected_contact_version."""

    points = ContactPointSerializer(many=True, read_only=True)

    class Meta:
        model = Contact
        fields = ["id", "version", "kind", "first_name", "last_name", "company_name", "notes", "points"]


class LeadContactSerializer(serializers.ModelSerializer):
    """One person on one deal: the deal-specific role, side, label, primary flag and order."""

    contact = ContactSerializer(read_only=True)

    class Meta:
        model = LeadContact
        fields = ["id", "role", "side", "label", "is_primary", "position", "contact"]


class PropertySerializer(serializers.ModelSerializer):
    class Meta:
        model = Property
        exclude = ["company"]


class LeadPropertySerializer(serializers.ModelSerializer):
    property = PropertySerializer(read_only=True)

    class Meta:
        model = LeadProperty
        fields = ["id", "is_primary", "property"]


class SeatSerializer(serializers.ModelSerializer):
    membership_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = LeadSeat
        fields = ["role", "membership_id", "assigned_at"]


class TagRefSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="tag.id", read_only=True)
    name = serializers.CharField(source="tag.name", read_only=True)
    color = serializers.CharField(source="tag.color", read_only=True)

    class Meta:
        model = LeadTag
        fields = ["id", "name", "color"]


class _LeadBase(serializers.ModelSerializer):
    board = _KeyedRef(read_only=True)
    stage = _KeyedRef(read_only=True)
    channel = _Ref(read_only=True, allow_null=True)
    vendor = _Ref(read_only=True, allow_null=True)
    source = _Ref(read_only=True, allow_null=True)
    seats = SeatSerializer(many=True, read_only=True)
    tags = TagRefSerializer(source="tag_links", many=True, read_only=True)


class LeadCardSerializer(_LeadBase):
    """One row of a lead list: what a board card or table row shows."""

    name = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    address = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = [
            "id", "number", "name", "phone", "address", "board", "stage", "stage_entered_at", "temperature",
            "channel", "vendor", "source", "seats", "tags", "asking_price", "archived_at", "created_at", "updated_at",
        ]

    @staticmethod
    def _primary_contact(lead):
        links = lead.contact_links.all()  # prefetched: the primary link only
        return links[0].contact if links else None

    def get_name(self, lead) -> str:
        contact = self._primary_contact(lead)
        return contact.display_name if contact else ""

    def get_phone(self, lead) -> str:
        contact = self._primary_contact(lead)
        points = [p for p in contact.points.all() if p.kind == "phone"] if contact else []
        return points[0].value if points else ""

    def get_address(self, lead) -> str:
        links = lead.property_links.all()
        return links[0].property.one_line_address if links else ""


class CurrentDealTypeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    key = serializers.CharField(help_text="Stable machine key; never changes when the label is renamed.")
    label = serializers.CharField()


def under_mao(deal, lead):
    """
    D2.3b-1: Under MAO, calculated on read and never stored [LEO]: the applicable MAO minus the
    contract price. The applicable MAO is the lead's Novation MAO for a Novation deal when it is set,
    otherwise its Cash MAO [inference from the live examples, pending another Novation example].
    None when there is no applicable MAO or no contract price (a Retail Listing deal has none).
    May be negative (the deal is above its MAO).
    """
    if deal.contract_price is None:
        return None
    mao = lead.novation_mao if deal.deal_type_key == dt.NOVATION and lead.novation_mao is not None else lead.cash_mao
    return None if mao is None else mao - deal.contract_price


class ExpenseSerializer(serializers.Serializer):
    """D2.3b-2: one expense of a Deal (Category, Amount, optional Note) [LEO]."""

    id = serializers.UUIDField()
    category = serializers.ChoiceField(choices=EXPENSE_CATEGORIES)
    category_label = serializers.CharField(source="get_category_display")
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    note = serializers.CharField(allow_blank=True)
    version = serializers.IntegerField(help_text="Send as expected_version to edit or delete this expense.")
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


def expenses_of(deal):
    """The Deal's expenses in list order (uses the lead detail prefetch when present)."""
    return list(deal.expenses.all())


_TOTAL_FIELD = serializers.DecimalField(max_digits=16, decimal_places=2, help_text="The sum of the expense amounts.")
_PROFIT_FIELD = serializers.DecimalField(
    max_digits=16, decimal_places=2, allow_null=True,
    help_text="Calculated, never stored: revenue minus the total expenses; null when revenue is empty. May be "
    "negative when the expenses exceed the revenue.",
)


class _ExpenseFiguresMixin(serializers.Serializer):
    """``expenses``, ``expenses_total`` and ``profit`` of a Deal (D2.3b-2)."""

    expenses = serializers.SerializerMethodField()
    expenses_total = serializers.SerializerMethodField()
    profit = serializers.SerializerMethodField()

    def _rows(self, deal):
        cache = self.context.setdefault("_expense_rows", {})
        if deal.pk not in cache:
            cache[deal.pk] = expenses_of(deal)
        return cache[deal.pk]

    @extend_schema_field(ExpenseSerializer(many=True))
    def get_expenses(self, deal):
        return ExpenseSerializer(self._rows(deal), many=True).data

    @extend_schema_field(_TOTAL_FIELD)
    def get_expenses_total(self, deal):
        return f"{expenses_total(self._rows(deal)):.2f}"

    @extend_schema_field(_PROFIT_FIELD)
    def get_profit(self, deal):
        value = profit(deal.revenue, self._rows(deal))
        return None if value is None else f"{value:.2f}"


class CurrentDealSerializer(_ExpenseFiguresMixin, serializers.Serializer):
    """
    The lead's current Deal (design §4, §6.2): D2.2c-3 H1, and from D2.3b-1 the latest one whatever
    its status (``deal_editing.pick_current``), with its version (for editing), the Dispositions
    figures, the editable Under contract date and the calculated Under MAO. Read only. Pass the
    lead as ``context["lead"]`` for Under MAO (null without it). D2.3b-2: its expenses, their total
    and the calculated Profit.
    """

    id = serializers.UUIDField()
    deal_type = serializers.SerializerMethodField()
    status = serializers.ChoiceField(choices=Deal.Status.values)
    contract_price = serializers.DecimalField(max_digits=14, decimal_places=2, allow_null=True)
    listed_at = serializers.DecimalField(max_digits=14, decimal_places=2, allow_null=True)
    projected_fee = serializers.DecimalField(max_digits=14, decimal_places=2, allow_null=True)
    scheduled_closing_date = serializers.DateField(allow_null=True)
    contract_sent_on = serializers.DateField(allow_null=True)
    listing_agreement_sent_on = serializers.DateField(allow_null=True)
    opened_at = serializers.DateTimeField()
    # D2.3b-1
    buyer_price = serializers.DecimalField(max_digits=14, decimal_places=2, allow_null=True)
    revenue = serializers.DecimalField(
        max_digits=14, decimal_places=2, allow_null=True, help_text="The assignment fee.",
    )
    under_contract_on = serializers.DateField(
        allow_null=True, help_text="The editable Under contract date (a business date, not opened_at).",
    )
    cancelled_at = serializers.DateTimeField(allow_null=True)
    closed_at = serializers.DateTimeField(allow_null=True)
    version = serializers.IntegerField(help_text="Send as expected_version / deal_expected_version to edit.")
    under_mao = serializers.SerializerMethodField()

    @extend_schema_field(CurrentDealTypeSerializer)
    def get_deal_type(self, deal):
        t = deal.deal_type
        return {"id": t.pk, "key": t.key, "label": t.label}

    @extend_schema_field(serializers.DecimalField(
        max_digits=15, decimal_places=2, allow_null=True,
        help_text="Calculated, never stored: (Novation MAO for a Novation deal when set, else Cash MAO) minus the "
        "contract price; null without an applicable MAO or contract price.",
    ))
    def get_under_mao(self, deal):
        lead = self.context.get("lead")
        value = under_mao(deal, lead) if lead is not None else None
        return None if value is None else f"{value:.2f}"


def current_deal_of(lead):
    """
    The lead's current Deal (``deal_editing.pick_current``): its open one, otherwise its latest
    cancelled or closed one (D2.3b-1 [LEO]), or None. Uses the ``deal_list`` prefetch of the lead
    detail read path when present (no extra query per lead); otherwise one query. Only a Deal of the
    lead's own company is returned.
    """
    if hasattr(lead, "deal_list"):
        deals = lead.deal_list
    else:
        deals = list(Deal.objects.filter(lead=lead).select_related("deal_type"))
    return pick_current(deals, lead.company_id)


class LeadDetailSerializer(_LeadBase):
    created_by_id = serializers.UUIDField(read_only=True, allow_null=True)
    contacts = LeadContactSerializer(source="contact_links", many=True, read_only=True)
    properties = LeadPropertySerializer(source="property_links", many=True, read_only=True)
    current_deal = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = [
            "id", "number", "board", "stage", "stage_entered_at", "temperature", "channel", "vendor", "source",
            *c.MONEY_FIELDS, "offer_pct", "contacts", "properties", "seats", "tags", "current_deal", "created_by_id",
            "version",
            "archived_at", "created_at", "updated_at",
        ]

    @extend_schema_field(CurrentDealSerializer(allow_null=True))
    def get_current_deal(self, lead):
        """The current Deal (open, else the latest cancelled or closed one), or null without any (D2.3b-1)."""
        deal = current_deal_of(lead)
        return None if deal is None else CurrentDealSerializer(deal, context={"lead": lead}).data


class DuplicatePhoneSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    duplicates = LeadCardSerializer(many=True)


# --- L1b-1 requests and responses -----------------------------------------------------------


class LeadUpdateSerializer(CompanyScopedSerializerMixin, serializers.Serializer):
    """PATCH: expected_version plus any of the editable fields (sent = changed to that value)."""

    expected_version = serializers.IntegerField(min_value=1)
    temperature = serializers.ChoiceField(choices=c.TEMPERATURES, required=False, allow_blank=True)
    asking_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    last_offer = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    arv = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    cash_mao = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    rehab_estimate = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    novation_mao = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    list_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    offer_pct = serializers.DecimalField(  # D2.3b-1: no range enforced (LEO's rule unobserved)
        max_digits=9, decimal_places=3, required=False, allow_null=True,
        help_text="Offer %: a percentage of ARV, stored as sent (three decimals); never calculated.",
    )
    vendor = CompanyScopedRelatedField(queryset=Vendor.objects.all(), required=False, allow_null=True)
    source = CompanyScopedRelatedField(queryset=Source.objects.all(), required=False, allow_null=True)


def _amount(help_text=""):
    return serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True, help_text=help_text,
    )


class DealUpdateSerializer(serializers.Serializer):
    """D2.3b-1 PATCH of the current Deal: expected_version (the Deal's) plus any of these (sent = set)."""

    expected_version = serializers.IntegerField(min_value=1, help_text="The Deal's version.")
    buyer_price = _amount()
    revenue = _amount("The assignment fee.")
    deal_type = serializers.UUIDField(required=False, help_text="A DealType id; allowed on open, cancelled and closed deals.")
    under_contract_on = serializers.DateField(required=False, allow_null=True)


class AcquisitionsUpdateSerializer(serializers.Serializer):
    """
    D2.3b-1 PATCH of the Acquisitions section: one Save for the Lead's and the Deal's fields together.
    expected_version is the lead's; deal_expected_version (the Deal's) is required with any Deal field.
    """

    expected_version = serializers.IntegerField(min_value=1, help_text="The lead's version.")
    deal_expected_version = serializers.IntegerField(min_value=1, required=False)
    # Lead-owned (the same columns as the lead PATCH)
    asking_price = _amount()
    last_offer = _amount()
    arv = _amount()
    cash_mao = _amount()
    rehab_estimate = _amount("Rehab costs.")
    novation_mao = _amount()
    offer_pct = serializers.DecimalField(
        max_digits=9, decimal_places=3, required=False, allow_null=True,
        help_text="Offer %: a percentage of ARV, stored as sent (three decimals); never calculated.",
    )
    list_price = _amount()
    # Deal-owned
    contract_price = _amount("Under contract price (contract deal types).")
    listed_at = _amount("The listing price (Retail Listing).")
    projected_fee = _amount()
    deal_type = serializers.UUIDField(required=False)
    under_contract_on = serializers.DateField(required=False, allow_null=True)


class ExpenseCreateSerializer(serializers.Serializer):
    """D2.3b-2 POST of an expense. The category defaults to Rehab, like LEO's Add form."""

    category = serializers.ChoiceField(choices=EXPENSE_CATEGORIES, default=DEFAULT_EXPENSE_CATEGORY)
    amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0,
        help_text="Stored as sent. Closing costs / Commission percentages are calculated by the client "
        "(percentage x buyer price); no percentage is stored.",
    )
    note = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=EXPENSE_NOTE_MAX,
                                 trim_whitespace=False)


class ExpenseUpdateSerializer(serializers.Serializer):
    """D2.3b-2 PATCH of an expense: expected_version (the expense's) plus any of these (sent = set)."""

    expected_version = serializers.IntegerField(min_value=1, help_text="The expense's version.")
    category = serializers.ChoiceField(choices=EXPENSE_CATEGORIES, required=False)
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False)
    note = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=EXPENSE_NOTE_MAX,
                                 trim_whitespace=False)


class ExpenseListSerializer(_ExpenseFiguresMixin, serializers.Serializer):
    """D2.3b-2: a Deal's expenses with their total and the calculated Profit."""

    deal = serializers.UUIDField(source="pk")


class DealVersionConflictSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    current_version = serializers.IntegerField()


class DealEditInvalidSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    fields = serializers.DictField(child=serializers.ListField(child=serializers.DictField()))


class MoveFormSubmissionSerializer(serializers.Serializer):
    """Documentation of ``form`` (D2.2c-2). The move service validates it against the destination's gate."""

    gate = serializers.ChoiceField(
        choices=["cold", "dead", "cancelled", "under_contract"],
        help_text="The gate the form is for. The server computes the gate from the destination; a different one is "
        "409 gate_mismatch.",
    )
    reason = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="cold / dead: the MoveReason id (required). cancelled: the CancellationReason id, required when the "
        "category has enabled reasons and refused when it has none.",
    )
    category = serializers.UUIDField(required=False, help_text="cancelled only: the CancellationCategory id (required).")
    note = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=10_000,
        help_text="dead, under_contract: optional. cancelled: required when the reason requires a note (Other). cold: not "
        "accepted. Trimmed; empty means none. Stored as a lead note.",
    )
    # D2.2c-3 H3: the Under Contract hand-off (a Sales board into the Under Contract board).
    deal_type = serializers.UUIDField(
        required=False, help_text="under_contract: the DealType id (required; enabled and not removed). Its key picks "
        "the variant: Retail Listing uses listed_at / listing_agreement_sent_on, every other type contract_price / "
        "contract_sent_on; the other variant's fields are refused (not_allowed).",
    )
    contract_price = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True,
        help_text="under_contract, contract types: required.",
    )
    listed_at = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True,
        help_text="under_contract, Retail Listing: required.",
    )
    projected_fee = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False, help_text="under_contract: required.",
    )
    scheduled_closing_date = serializers.DateField(required=False, allow_null=True, help_text="under_contract: optional.")
    contract_sent_on = serializers.DateField(
        required=False, allow_null=True, help_text="under_contract, contract types: optional.",
    )
    listing_agreement_sent_on = serializers.DateField(
        required=False, allow_null=True, help_text="under_contract, Retail Listing: optional.",
    )
    dispo = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="under_contract: the Dispo (operations seat) member: an active member with the Operations job role, "
        "not Read Only. Required except for Retail Listing.",
    )
    tc = serializers.UUIDField(
        required=False, help_text="under_contract: the TC seat member: an active member with the TC job role, not Read "
        "Only. Required.",
    )


@extend_schema_field(MoveFormSubmissionSerializer)
class _MoveFormField(serializers.DictField):
    """The raw form object: validated by the move service, never here (unknown keys must be refused, not dropped)."""


class LeadMoveSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    board = serializers.UUIDField()
    stage = serializers.UUIDField()
    reason = serializers.CharField(max_length=200, required=False, allow_blank=True, trim_whitespace=True, default="")
    # D2.2c-2 Phase 2: gated submissions.
    form = _MoveFormField(
        required=False, allow_null=True,
        help_text="The destination's move form (Cold, Dead, Cancelled, Under Contract from a Sales board). Without it a gated move is 409 move_form_required. "
        "With it, reason must be empty.",
    )
    request_id = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="Optional idempotency id of this submission, reused on automatic retries. Only with a form.",
    )

    def validate(self, attrs):
        if attrs.get("request_id") is not None and attrs.get("form") is None:
            raise serializers.ValidationError({"request_id": ["Send request_id only with a form."]})
        return attrs


class ExpectedVersionSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)


class VersionConflictSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    current_version = serializers.IntegerField()


class _GateSerializer(serializers.Serializer):
    key = serializers.CharField()
    supported = serializers.BooleanField(
        required=False, help_text="Present with move_form_required and gate_mismatch (D2.2c-2).",
    )
    requires = serializers.ListField(child=serializers.CharField())


class _BlockedStageSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    board = serializers.UUIDField()
    key = serializers.CharField()
    name = serializers.CharField()
    manual_move = serializers.BooleanField()


class MoveBlockedSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    gate = _GateSerializer(
        allow_null=True,
        help_text="The server's gate; null with gate_mismatch for a move without one, and with stage_automation_only.",
    )
    stage = _BlockedStageSerializer(
        required=False, help_text="Present with stage_automation_only only: the refused destination (manual_move false).",
    )
    fields = serializers.DictField(
        child=serializers.ListField(child=serializers.DictField(child=serializers.CharField())), required=False,
        help_text='Present with seat_already_held only (D2.2c-3 hand-off): {"dispo" | "tc": [{"code": '
        '"seat_already_held"}]}. deal_already_open and recontract_not_supported carry no gate.',
    )


class MoveFormInvalidSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    fields = serializers.DictField(
        child=serializers.ListField(child=serializers.DictField(child=serializers.CharField())),
        help_text='move_form_invalid: {"<field>": [{"code": "<code>"}]}.',
    )


class _ActorSerializer(serializers.Serializer):
    membership_id = serializers.UUIDField()
    name = serializers.CharField()


class ActivityItemSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["event", "stage_history", "note"])
    id = serializers.UUIDField()
    kind = serializers.CharField()
    created_at = serializers.DateTimeField()
    source = serializers.CharField()
    actor = _ActorSerializer(allow_null=True)
    data = serializers.DictField()


# --- L1b-2 seats ----------------------------------------------------------------------------


class SeatAssignSerializer(serializers.Serializer):
    """PUT seats/{role}/: who takes the seat. The member is validated by the seat policy."""

    expected_version = serializers.IntegerField(min_value=1)
    membership = serializers.UUIDField()


# --- L1b-3 notes and tags -------------------------------------------------------------------

HEX_COLOR = r"^(#[0-9a-fA-F]{6})?$"


class _StrictCharField(serializers.CharField):
    """A CharField that refuses numbers and booleans instead of turning them into text."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class NoteWriteSerializer(serializers.Serializer):
    """POST: body required. PATCH: body and / or pinned (``partial=True``)."""

    body = _StrictCharField(max_length=10_000, trim_whitespace=True, allow_blank=False)
    pinned = serializers.BooleanField(required=False)


class NoteSerializer(serializers.ModelSerializer):
    author = serializers.SerializerMethodField()

    class Meta:
        model = LeadNote
        fields = ["id", "body", "pinned", "author", "created_at", "updated_at"]

    def get_author(self, note) -> dict | None:
        member = note.author
        if member is None:
            return None
        return {"membership_id": str(member.pk), "name": f"{member.user.first_name} {member.user.last_name}".strip()}


class TagWriteSerializer(serializers.Serializer):
    """POST: name required, color optional. PATCH: either (``partial=True``)."""

    name = _StrictCharField(max_length=60, trim_whitespace=True, allow_blank=False)
    color = serializers.RegexField(HEX_COLOR, max_length=7, required=False, allow_blank=True)

    def validate_color(self, value):
        return value.lower()


class TagSerializer(serializers.ModelSerializer):
    usage_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Tag
        fields = ["id", "name", "color", "usage_count", "created_at", "updated_at"]


# --- L1b-4a.1 contacts on a deal ------------------------------------------------------------


class LeadContactsSerializer(serializers.Serializer):
    """The people on a deal and the lead's version (for the next deal-level change)."""

    lead_version = serializers.IntegerField()
    contacts = LeadContactSerializer(many=True)


class _PersonFieldsSerializer(serializers.Serializer):
    first_name = _StrictCharField(max_length=100, trim_whitespace=True, allow_blank=True, required=False)
    last_name = _StrictCharField(max_length=100, trim_whitespace=True, allow_blank=True, required=False)
    company_name = _StrictCharField(max_length=150, trim_whitespace=True, allow_blank=True, required=False)
    notes = _StrictCharField(max_length=10_000, trim_whitespace=True, allow_blank=True, required=False)
    kind = serializers.ChoiceField(choices=Contact.Kind.choices, required=False)


class PersonCreateSerializer(_PersonFieldsSerializer):
    """A new person: a first or last name is required (checked by the service: ``name_required``)."""


class ContactLinkCreateSerializer(serializers.Serializer):
    """POST contacts/: ``contact`` (an existing person's id) or ``person`` (a new one), never both."""

    expected_version = serializers.IntegerField(min_value=1)
    role = serializers.ChoiceField(choices=c.CONTACT_ROLES)
    side = serializers.ChoiceField(choices=c.CONTACT_SIDES, required=False, allow_blank=True, default="")
    label = _StrictCharField(max_length=c.LABEL_MAX, trim_whitespace=True, allow_blank=True, required=False, default="")
    contact = serializers.UUIDField(required=False)
    person = PersonCreateSerializer(required=False)

    def validate(self, attrs):
        if ("contact" in attrs) == ("person" in attrs):
            raise serializers.ValidationError("Send either contact or person.", code="invalid_request")
        return attrs


class ContactLinkUpdateSerializer(serializers.Serializer):
    """PATCH contacts/{link}/: any of role, side, label, is_primary (true only)."""

    expected_version = serializers.IntegerField(min_value=1)
    role = serializers.ChoiceField(choices=c.CONTACT_ROLES, required=False)
    side = serializers.ChoiceField(choices=c.CONTACT_SIDES, required=False, allow_blank=True)
    label = _StrictCharField(max_length=c.LABEL_MAX, trim_whitespace=True, allow_blank=True, required=False)
    is_primary = serializers.BooleanField(required=False)


class PersonUpdateSerializer(_PersonFieldsSerializer):
    """PATCH contacts/{link}/person/: any person field; expected_contact_version is the person's version."""

    expected_contact_version = serializers.IntegerField(min_value=1)


class ContactVersionConflictSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    current_version = serializers.IntegerField()
