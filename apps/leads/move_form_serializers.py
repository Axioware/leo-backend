"""Stage D2.2c-1: response shapes of GET move-forms/ and of the board gate hints (``move_forms`` builds them)."""

from rest_framework import serializers

REQUIREDNESS = ["yes", "no", "unknown", "conditional"]


class MoveFormOptionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    key = serializers.CharField(help_text="Stable machine key; never changes when the label is renamed.")
    label = serializers.CharField()
    parent_id = serializers.UUIDField(
        allow_null=True, help_text="For a field with depends_on: the id of the option of that field this option belongs to.",
    )
    requires_note = serializers.BooleanField(help_text="Choosing this option makes a conditional note required.")
    requires_reason = serializers.BooleanField(
        help_text="Choosing this option (a cancellation category) makes the conditional reason required: "
        "true when the category has enabled reasons.",
    )
    position = serializers.IntegerField(
        required=False,
        help_text="Deal-type options only (the Under Contract deal_type field): the type's configured order.",
    )
    contract_fields = serializers.BooleanField(
        required=False, help_text="Deal-type options only: this type uses contract_price / contract_sent_on.",
    )
    listing_fields = serializers.BooleanField(
        required=False, help_text="Deal-type options only: this type uses listed_at / listing_agreement_sent_on "
        "(Retail Listing).",
    )


class RequiredWhenSerializer(serializers.Serializer):
    field = serializers.CharField(help_text="The field whose chosen option decides.")
    option_flag = serializers.CharField(help_text="The option property that, when true, makes this field required.")


class MoveFormFieldSerializer(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.ChoiceField(
        choices=["choice", "text", "decimal", "date", "member"],
        help_text='decimal: a number or decimal string (0 or more, 2 decimals); date: "YYYY-MM-DD"; member: a '
        "membership id from options.",
    )
    required = serializers.ChoiceField(
        choices=REQUIREDNESS, help_text='"conditional": see required_when and otherwise_required. "unknown": unresolved; never guessed.',
    )
    required_when = RequiredWhenSerializer(allow_null=True, help_text='Set when required is "conditional".')
    otherwise_required = serializers.ChoiceField(
        choices=REQUIREDNESS, allow_null=True, help_text='Requiredness when the condition does not hold.',
    )
    depends_on = serializers.CharField(
        allow_null=True, help_text="Options are filtered by the option chosen in this field (their parent_id).",
    )
    options = MoveFormOptionSerializer(
        many=True, allow_null=True, help_text="Enabled options in order (members: the eligible ones); null otherwise.",
    )
    applies_when = RequiredWhenSerializer(
        allow_null=True,
        help_text="Set when the field belongs to the form only while the chosen option of field has option_flag; "
        "sent otherwise it is refused (not_allowed).",
    )
    default = serializers.UUIDField(
        allow_null=True,
        help_text="Member fields (dispo, tc): the company's default member when it is one of the options "
        "(still eligible), to preselect; null when there is none or it is no longer eligible. Null on every "
        "other field.",
    )


class MoveFormSerializer(serializers.Serializer):
    fields = MoveFormFieldSerializer(many=True)


class MoveGateDefinitionSerializer(serializers.Serializer):
    key = serializers.CharField()
    supported = serializers.BooleanField(
        help_text="True only when the move service accepts moves through this gate. A readable form does not make it true.",
    )
    refusal_code = serializers.CharField(
        allow_null=True, help_text="The 409 code moves through this gate get while it is not supported.",
    )
    form = MoveFormSerializer(allow_null=True, help_text="Null: no form definition is published for this gate yet.")


class MoveFormsSerializer(serializers.Serializer):
    gates = MoveGateDefinitionSerializer(many=True)


class GateHintSerializer(serializers.Serializer):
    key = serializers.CharField()
    supported = serializers.BooleanField(help_text="False: the move service refuses this move (409).")
