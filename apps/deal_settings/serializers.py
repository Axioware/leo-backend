"""Stage D2.2c-3 H5: the hand-off defaults settings API (``settings/deals/handoff-defaults/``)."""

from rest_framework import serializers


class DefaultMemberSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="The company membership id.")
    label = serializers.CharField(read_only=True, help_text="The member's full name, else their email.")
    eligible = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether the member may still hold the seat (active member and account, not Read Only, "
            "the seat's active job role). An ineligible default is ignored by the hand-off form."
        ),
    )


class HandoffDefaultsSerializer(serializers.Serializer):
    dispo = DefaultMemberSerializer(read_only=True, allow_null=True, help_text="The default Dispo, or null.")
    tc = DefaultMemberSerializer(read_only=True, allow_null=True, help_text="The default TC, or null.")


class HandoffDefaultsPatchSerializer(serializers.Serializer):
    """Documentation of the PATCH body: send either or both; null clears."""

    dispo = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="A membership id with the active Operations job role (active, not Read Only), or null to clear.",
    )
    tc = serializers.UUIDField(
        required=False, allow_null=True,
        help_text="A membership id with the active TC job role (active, not Read Only), or null to clear.",
    )


class FieldCodeSerializer(serializers.Serializer):
    code = serializers.CharField()


class HandoffDefaultsInvalidSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.ChoiceField(choices=["handoff_defaults_invalid"])
    fields = serializers.DictField(
        child=FieldCodeSerializer(many=True),
        help_text=(
            '{"dispo" | "tc": [{"code"}]}: invalid (not a UUID), seat_holder_not_found (unknown, '
            "another company's, not active, account disabled), seat_holder_read_only, "
            "seat_holder_ineligible (no active Operations / TC job role)."
        ),
    )
