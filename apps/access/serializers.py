"""
Shapes of the company access endpoints: GET /api/v1/companies/{company_id}/me/ (Stage 10, step 5:
the caller's OWN context), the members list's access view (step 7), and Stage 11.2's permission
catalog and member access card.
"""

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


# --- Stage 11.2: the permission catalog and a member's access card ------------------------------

VALUE_SCHEMA = {"oneOf": [{"type": "boolean"}, {"type": "string"}]}


class PermissionDefaultsSerializer(serializers.Serializer):
    admin = serializers.SerializerMethodField()
    user = serializers.SerializerMethodField()
    read_only = serializers.SerializerMethodField()

    @extend_schema_field(VALUE_SCHEMA)
    def get_admin(self, definition):
        return definition.admin

    @extend_schema_field(VALUE_SCHEMA)
    def get_user(self, definition):
        return definition.user

    @extend_schema_field(VALUE_SCHEMA)
    def get_read_only(self, definition):
        return definition.read_only


class PermissionDefinitionSerializer(serializers.Serializer):
    """
    One entry of the permission registry, as the access matrix needs it: the same for every
    company (it is code, not data). ``defaults`` are the values of each access level before any
    override; ``choices`` (lowest first) only for a choice permission. Internal notes
    (``description``, ``provisional``) are not exposed.
    """

    code = serializers.CharField(read_only=True)
    module = serializers.CharField(read_only=True)
    action = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    kind = serializers.ChoiceField(choices=["boolean", "choice"], read_only=True)
    choices = serializers.ListField(child=serializers.CharField(), read_only=True)
    defaults = PermissionDefaultsSerializer(source="*", read_only=True)
    admin_only = serializers.BooleanField(read_only=True, help_text="Can never be granted to a non-Admin.")
    admin_grant_only = serializers.BooleanField(
        read_only=True, help_text="Only an Admin may grant it, whatever the granting manager holds."
    )
    read_only_safe = serializers.BooleanField(read_only=True, help_text="Read Only members may hold it.")


class StoredOverrideSerializer(serializers.Serializer):
    """A stored grant or deny of one permission (D1: shown only to Admins and access managers)."""

    code = serializers.CharField(read_only=True)
    effect = serializers.ChoiceField(choices=["grant", "deny"], read_only=True)
    value = serializers.CharField(read_only=True, help_text="The granted choice; empty otherwise.")
    retired = serializers.BooleanField(
        read_only=True, help_text="The permission is retired from the catalog: the row is kept but has no effect."
    )


class AccessLevelChangeSerializer(serializers.Serializer):
    """Body of PUT .../members/{membership_id}/access-level/."""

    access_level = serializers.ChoiceField(choices=CompanyMembership.AccessLevel.values)


class PermissionOverrideSetSerializer(serializers.Serializer):
    """Body of PUT .../members/{membership_id}/permissions/{code}/: one override of that permission."""

    effect = serializers.ChoiceField(choices=["grant", "deny"])
    value = serializers.CharField(
        allow_blank=True, required=False, default="", max_length=50,
        help_text="For a choice permission's grant: the choice granted. Empty otherwise.",
    )


class MemberAccessCardSerializer(serializers.Serializer):
    """
    A member's access card: level, EFFECTIVE permissions (what the server enforces) and the
    STORED overrides behind them. Expects ``{"membership", "permissions", "overrides"}``.
    """

    id = serializers.UUIDField(source="membership.pk", read_only=True)
    access_level = serializers.ChoiceField(
        source="membership.access_level", choices=CompanyMembership.AccessLevel.values, read_only=True
    )
    permissions = serializers.SerializerMethodField()
    overrides = StoredOverrideSerializer(many=True, read_only=True)

    @extend_schema_field({**PERMISSIONS_SCHEMA, "description": "The member's effective permission values."})
    def get_permissions(self, card):
        return card["permissions"]
