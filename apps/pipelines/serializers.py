"""Stage L1a: response shapes of the board endpoints."""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.leads import gates

from .models import Board, Stage


class MoveRestrictionSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=gates.RESTRICTION_KINDS,
        help_text="automation_only: leads enter only through automation (LEO: AI ONLY). operational_hold: "
        "an operational hold refuses every manual move in (LEO: Pre-Operation hold off).",
    )
    code = serializers.ChoiceField(
        choices=gates.RESTRICTION_CODES,
        help_text="The 409 code a manual move into the stage is answered with.",
    )
    gate = serializers.CharField(allow_null=True, help_text="The hold's gate key (pre_operation_hold); null for automation_only.")
    detail = serializers.CharField(help_text="Why, in one sentence.")


class StageSerializer(serializers.ModelSerializer):
    manual_move = serializers.BooleanField(
        read_only=True,
        help_text="False for an automation-only stage (LEO: AI ONLY); a manual move into it is refused "
        "with 409 stage_automation_only.",
    )
    move_restriction = serializers.SerializerMethodField(
        help_text="Null when a manual move into the stage may be attempted (it may still need a form). Otherwise "
        "why EVERY manual move into it is refused, whatever the lead, its board or its form; the move "
        "service answers with ``code``. Independent of is_active (stage_inactive).",
    )

    class Meta:
        model = Stage
        fields = ["id", "key", "name", "position", "color", "built_in", "is_protected", "is_active", "manual_move", "move_restriction"]

    @extend_schema_field(MoveRestrictionSerializer(allow_null=True))
    def get_move_restriction(self, stage):
        restriction = gates.destination_restriction(stage)
        if restriction is None:
            return None
        return {"kind": restriction.kind, "code": restriction.code, "gate": restriction.gate, "detail": restriction.detail}


class BoardSerializer(serializers.ModelSerializer):
    stages = StageSerializer(many=True, read_only=True)

    class Meta:
        model = Board
        fields = ["id", "key", "name", "kind", "position", "built_in", "is_active", "stages"]
