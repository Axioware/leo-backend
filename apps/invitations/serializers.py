"""
Invitation API shapes. The token digest is never a field; the raw token appears
only as ``invite_url`` in the response that creates or resends an invitation.
"""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import CompanyMembership, JobRole
from apps.common.drf import CompanyScopedRelatedField, CompanyScopedSerializerMixin

from . import tokens
from .models import Invitation


class PermissionSettingSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=100)
    effect = serializers.ChoiceField(choices=["grant", "deny"])
    value = serializers.CharField(max_length=50, allow_blank=True, required=False, default="")


class InvitationCreateSerializer(CompanyScopedSerializerMixin, serializers.Serializer):
    email = serializers.CharField(max_length=254)
    access_level = serializers.ChoiceField(
        choices=CompanyMembership.AccessLevel.values,
        default=CompanyMembership.AccessLevel.USER,
    )
    # An id from another company is rejected exactly like one that does not exist.
    job_role_ids = serializers.ListField(
        child=CompanyScopedRelatedField(queryset=JobRole.objects.all()),
        required=False, default=list,
    )
    permissions = PermissionSettingSerializer(many=True, required=False, default=list)


class JobRoleSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class InvitationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.CharField()
    access_level = serializers.CharField()
    permissions = serializers.JSONField()
    job_roles = serializers.SerializerMethodField()
    invited_by = serializers.SerializerMethodField()
    state = serializers.CharField()
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()
    email_sent = serializers.SerializerMethodField()

    @extend_schema_field({"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string", "format": "uuid"}, "name": {"type": "string"}}}})
    def get_job_roles(self, obj):
        return [
            {"id": link.job_role_id, "name": link.job_role.name}
            for link in obj.job_role_links.all()
        ]

    @extend_schema_field({"type": "object", "properties": {"membership_id": {"type": "string", "format": "uuid"}, "name": {"type": "string"}}})
    def get_invited_by(self, obj):
        user = obj.invited_by.user
        return {"membership_id": obj.invited_by_id, "name": user.get_full_name() or user.email}

    def get_email_sent(self, obj) -> bool:
        return obj.email_sent_at is not None


class CreatedInvitationSerializer(InvitationSerializer):
    """The one response that carries the link."""

    invite_url = serializers.CharField(read_only=True)


class TokenSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=tokens.MAX_TOKEN_LENGTH, trim_whitespace=True)


class AcceptSerializer(TokenSerializer):
    password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, write_only=True, trim_whitespace=False
    )
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")


class PreviewSerializer(serializers.Serializer):
    company_name = serializers.CharField()
    email = serializers.CharField()
    access_level = serializers.CharField()
    expires_at = serializers.DateTimeField()
    user_exists = serializers.BooleanField()
    next_step = serializers.ChoiceField(
        choices=["sign_in", "create_account", "confirm_email"], read_only=True,
        help_text=(
            "sign_in: an account exists, sign in and accept. create_account: emailed link, "
            "choose a password. confirm_email: copy link and no account, use send-link to "
            "have the link emailed to the invited address."
        ),
    )


class AcceptedSerializer(serializers.Serializer):
    company_id = serializers.UUIDField()
    membership_id = serializers.UUIDField()
    status = serializers.CharField()
    access_level = serializers.CharField()


class LinkSentSerializer(serializers.Serializer):
    detail = serializers.CharField()
