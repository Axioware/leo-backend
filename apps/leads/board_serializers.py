"""Stage D2.0: response shapes of the Kanban board endpoints (``board.py`` builds the data)."""

from rest_framework import serializers

from apps.pipelines.models import Board

from .move_form_serializers import GateHintSerializer
from .serializers import LeadCardSerializer


class BoardCardSerializer(LeadCardSerializer):
    """A board card: the lead list card plus ``version`` (the expected_version of a move)."""

    class Meta(LeadCardSerializer.Meta):
        fields = [*LeadCardSerializer.Meta.fields, "version"]


class BoardRefSerializer(serializers.ModelSerializer):
    class Meta:
        model = Board
        fields = ["id", "key", "name", "kind", "position"]


class BoardTabSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    key = serializers.CharField()
    name = serializers.CharField()
    kind = serializers.CharField()
    position = serializers.IntegerField()
    count = serializers.IntegerField(help_text="Matching leads on this board's own columns; never the hand-off.")


class BoardColumnSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The stage id.")
    key = serializers.CharField()
    name = serializers.CharField()
    color = serializers.CharField()
    position = serializers.IntegerField()
    count = serializers.IntegerField(help_text="All matching leads in the column, not the loaded page.")
    cards = BoardCardSerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True, help_text="Pass to the column endpoint for the next 50.")
    move_gate = GateHintSerializer(
        allow_null=True, help_text="Hint only: the gate of a move here from another column of this board; null: none.",
    )
    entry_gate = GateHintSerializer(
        allow_null=True, help_text="Hint only: the gate of a move here from another board; null: none.",
    )


class HandoffColumnSerializer(serializers.Serializer):
    id = serializers.CharField(help_text='Always "handoff": the column endpoint\'s identifier.')
    name = serializers.CharField(help_text="The Operations source board's name.")
    source_board = BoardRefSerializer()
    count = serializers.IntegerField(help_text="All matching leads on the Operations source board.")
    cards = BoardCardSerializer(many=True, help_text="Each card's board and stage are its current Operations ones.")
    next_cursor = serializers.CharField(allow_null=True)
    entry_gate = GateHintSerializer(
        allow_null=True,
        help_text="Hint only: the gate of a hand-off, a move from another board onto the source board's first stage.",
    )


class SortOptionSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()


class BoardSortSerializer(serializers.Serializer):
    active = serializers.CharField()
    options = SortOptionSerializer(many=True)


class FinancialsSerializer(serializers.Serializer):
    supported = serializers.BooleanField(help_text="False: there is no financial model yet; no totals are given.")


class BoardViewSerializer(serializers.Serializer):
    board = BoardRefSerializer()
    page_size = serializers.IntegerField()
    sort = BoardSortSerializer()
    header_total = serializers.IntegerField(help_text="This board's matching leads plus its hand-off count.")
    tabs = BoardTabSerializer(many=True)
    columns = BoardColumnSerializer(many=True)
    handoff = HandoffColumnSerializer(allow_null=True)
    financials = FinancialsSerializer()


class ColumnPageSerializer(serializers.Serializer):
    board_id = serializers.UUIDField()
    column = serializers.CharField(help_text='A stage id, or "handoff".')
    count = serializers.IntegerField(help_text="All matching leads in the column, not the page.")
    cards = BoardCardSerializer(many=True)
    next_cursor = serializers.CharField(allow_null=True)
