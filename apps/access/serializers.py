"""Shape of GET /api/v1/companies/{company_id}/me/ (Stage 10, step 5): the caller's OWN context."""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import CompanyMembership
from apps.accounts.serializers import CompanyBriefSerializer, MemberBasicSerializer, OwnMembershipSerializer

PERMISSIONS_SCHEMA = {
    "type": "object",
    "description": (
        "The caller's effective permission values in this workspace, exactly as the server "
        "enforces them: every registered code, true/false for a boolean permission, the "
        "effective choice (for example 'own' or 'all') for a choice permission."
    ),
    "additionalProperties": {"oneOf": [{"type": "boolean"}, {"type": "string"}]},
}


class CompanyContextSerializer(serializers.Serializer):
    company = CompanyBriefSerializer(read_only=True)
    membership = OwnMembershipSerializer(read_only=True)
    permissions = serializers.SerializerMethodField()

    @extend_schema_field(PERMISSIONS_SCHEMA)
    def get_permissions(self, context):
        return context["permissions"]


class MemberAccessSerializer(MemberBasicSerializer):
    """
    A teammate with their access, shown only to members allowed to manage access: email, access
    level, join date, last sign-in and their effective permissions (what the server enforces;
    stored grant and deny settings are not shown).
    """

    # Stage 10, step 7: ``context["permissions"]`` maps membership pk -> effective values (resolver).
    email = serializers.EmailField(source="user.email", read_only=True)
    access_level = serializers.ChoiceField(choices=CompanyMembership.AccessLevel.values, read_only=True)
    joined_at = serializers.DateTimeField(read_only=True, allow_null=True)
    last_login = serializers.DateTimeField(source="user.last_login", read_only=True, allow_null=True)
    permissions = serializers.SerializerMethodField()

    @extend_schema_field(PERMISSIONS_SCHEMA)
    def get_permissions(self, membership):
        return self.context["permissions"][membership.pk]
