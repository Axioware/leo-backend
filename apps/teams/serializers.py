from rest_framework import serializers

from apps.accounts.models import CompanyMembership
from apps.common.drf import CompanyScopedSerializerMixin

from .models import NAME_MAX_LENGTH, Team


class MemberSerializer(serializers.ModelSerializer):
    """A person, identified by their company membership id."""

    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)

    class Meta:
        model = CompanyMembership
        fields = ("id", "first_name", "last_name", "email")
        read_only_fields = fields


class TeamSerializer(CompanyScopedSerializerMixin, serializers.ModelSerializer):
    members = serializers.SerializerMethodField()

    class Meta:
        model = Team
        fields = ("id", "name", "members", "created_at", "updated_at")
        read_only_fields = fields

    def get_members(self, team) -> list[dict]:
        # ``member_links`` is prefetched by the view, in display order.
        return MemberSerializer([link.membership for link in team.member_links.all()], many=True).data


class TeamCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=NAME_MAX_LENGTH)
    member_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class TeamRenameSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=NAME_MAX_LENGTH)


class AddMemberSerializer(serializers.Serializer):
    membership_id = serializers.UUIDField()
