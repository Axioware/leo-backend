"""Stage L1a: request and response shapes of the lead endpoints."""

from rest_framework import serializers

from apps.common.drf import CompanyScopedRelatedField, CompanyScopedSerializerMixin
from apps.contacts.models import Contact, ContactPoint
from apps.sources.models import Source, Vendor

from . import constants as c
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


class LeadDetailSerializer(_LeadBase):
    created_by_id = serializers.UUIDField(read_only=True, allow_null=True)
    contacts = LeadContactSerializer(source="contact_links", many=True, read_only=True)
    properties = LeadPropertySerializer(source="property_links", many=True, read_only=True)

    class Meta:
        model = Lead
        fields = [
            "id", "number", "board", "stage", "stage_entered_at", "temperature", "channel", "vendor", "source",
            *c.MONEY_FIELDS, "contacts", "properties", "seats", "tags", "created_by_id", "version", "archived_at",
            "created_at", "updated_at",
        ]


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
    vendor = CompanyScopedRelatedField(queryset=Vendor.objects.all(), required=False, allow_null=True)
    source = CompanyScopedRelatedField(queryset=Source.objects.all(), required=False, allow_null=True)


class LeadMoveSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    board = serializers.UUIDField()
    stage = serializers.UUIDField()
    reason = serializers.CharField(max_length=200, required=False, allow_blank=True, trim_whitespace=True, default="")


class ExpectedVersionSerializer(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)


class VersionConflictSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    current_version = serializers.IntegerField()


class _GateSerializer(serializers.Serializer):
    key = serializers.CharField()
    requires = serializers.ListField(child=serializers.CharField())


class MoveBlockedSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()
    gate = _GateSerializer()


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
