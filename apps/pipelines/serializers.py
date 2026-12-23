"""Stage L1a: response shapes of the board endpoints."""

from rest_framework import serializers

from .models import Board, Stage


class StageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Stage
        fields = ["id", "key", "name", "position", "color", "built_in", "is_protected", "is_active"]


class BoardSerializer(serializers.ModelSerializer):
    stages = StageSerializer(many=True, read_only=True)

    class Meta:
        model = Board
        fields = ["id", "key", "name", "kind", "position", "built_in", "is_active", "stages"]
