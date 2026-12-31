"""Shapes of GET and POST /api/v1/companies/{company_id}/members/{membership_id}/removal/ (Stage 11.3)."""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import CompanyMembership

from .removal import NOT_YET_SUPPORTED, SENT_INVITATION_OPTIONS


class RemovalMemberSerializer(serializers.Serializer):
    """The member being removed, as an Admin sees them."""

    id = serializers.UUIDField(read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    access_level = serializers.ChoiceField(choices=CompanyMembership.AccessLevel.values, read_only=True)
    account_active = serializers.BooleanField(
        source="user.is_active", read_only=True,
        help_text="False for a disabled account. It can still be removed.",
    )
    joined_at = serializers.DateTimeField(read_only=True, allow_null=True)


class HeldTeamSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    would_be_left_empty = serializers.BooleanField(
        read_only=True, help_text="This member is the team's only person: removing them leaves it empty.",
    )


class HeldJobRoleSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.CharField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)


class HeldOverrideSerializer(serializers.Serializer):
    code = serializers.CharField(read_only=True)
    effect = serializers.ChoiceField(choices=["grant", "deny"], read_only=True)
    value = serializers.CharField(read_only=True)
    retired = serializers.BooleanField(read_only=True)


class SentInvitationSerializer(serializers.Serializer):
    """A pending, unexpired invitation this member sent. Links and permissions are not shown."""

    id = serializers.UUIDField(read_only=True)
    email = serializers.EmailField(read_only=True)
    access_level = serializers.ChoiceField(choices=CompanyMembership.AccessLevel.values, read_only=True)
    expires_at = serializers.DateTimeField(read_only=True)


class HoldingsSerializer(serializers.Serializer):
    teams = HeldTeamSerializer(many=True, read_only=True)
    job_roles = HeldJobRoleSerializer(many=True, read_only=True)
    overrides = HeldOverrideSerializer(many=True, read_only=True)
    sent_invitations = SentInvitationSerializer(many=True, read_only=True)
    handoff_defaults = serializers.ListField(
        child=serializers.ChoiceField(choices=["dispo", "tc"]), read_only=True,
        help_text="The company hand-off defaults this member is configured as (D2.2c-3 H5); removal clears them.",
    )
    deals = serializers.JSONField(read_only=True, allow_null=True, help_text="Always null: not tracked yet.")
    phone_lines = serializers.JSONField(read_only=True, allow_null=True, help_text="Always null: not tracked yet.")
    report_credit = serializers.JSONField(read_only=True, allow_null=True, help_text="Always null: not tracked yet.")


class HandoverOptionsSerializer(serializers.Serializer):
    sent_invitations = serializers.ListField(
        child=serializers.ChoiceField(choices=list(SENT_INVITATION_OPTIONS)), read_only=True,
    )


class RemovalPreviewSerializer(serializers.Serializer):
    """
    Steps "What they hold" and "Move the work" of the removal wizard. ``version`` identifies this
    exact state; confirming a removal will require it, so a plan made on a stale preview is refused.
    """

    member = RemovalMemberSerializer(read_only=True)
    blockers = serializers.ListField(
        child=serializers.ChoiceField(choices=["cannot_edit_self"]), read_only=True,
        help_text="Why the removal would be refused. Empty when it can go ahead.",
    )
    holdings = HoldingsSerializer(read_only=True)
    not_yet_supported = serializers.ListField(
        child=serializers.ChoiceField(choices=list(NOT_YET_SUPPORTED)), read_only=True,
        help_text="Holdings the backend does not track yet (shown as null in holdings).",
    )
    handover_options = HandoverOptionsSerializer(read_only=True)
    version = serializers.CharField(read_only=True, help_text="SHA-256 (hex) of the state shown.")


# --- confirming a removal (Phase 2) ---------------------------------------------------------------

# Accepted on POST: every handover the preview offers (D3).
ACCEPTED_SENT_INVITATION_OPTIONS = SENT_INVITATION_OPTIONS


class RemovalRequestSerializer(serializers.Serializer):
    """Body of POST .../removal/: the plan confirmed, as previewed."""

    # Exactly 64 lowercase hexadecimal characters. No trimming, and the length bounds are needed
    # too: ``$`` also matches before a final newline, so the pattern alone would accept "...\n".
    expected_version = serializers.RegexField(
        r"^[0-9a-f]{64}$", min_length=64, max_length=64, trim_whitespace=False,
        help_text="The ``version`` of the preview this removal confirms.",
    )
    sent_invitations = serializers.ChoiceField(
        choices=list(ACCEPTED_SENT_INVITATION_OPTIONS), required=False, default="revoke",
        help_text=(
            "What happens to the pending invitations this member sent: revoke (both links die) or "
            "take_over (you become the inviter; new links are emailed and the 48 hours restart)."
        ),
    )


class RemovalResultSerializer(serializers.Serializer):
    """What a confirmed removal did."""

    id = serializers.UUIDField(source="membership_id", read_only=True)
    status = serializers.SerializerMethodField()
    teams_left = serializers.ListField(
        child=serializers.UUIDField(), read_only=True, help_text="Teams the member was taken off.",
    )
    invitations_revoked = serializers.ListField(
        child=serializers.UUIDField(), read_only=True,
        help_text="Pending invitations this member had sent, now revoked (empty for take_over).",
    )
    invitations_taken_over = serializers.ListField(
        child=serializers.UUIDField(), read_only=True,
        help_text="Pending invitations this member had sent, now yours (empty for revoke).",
    )
    handoff_defaults_cleared = serializers.ListField(
        child=serializers.ChoiceField(choices=["dispo", "tc"]), read_only=True,
        help_text="The company hand-off defaults that named this member, now cleared (D2.2c-3 H5).",
    )

    @extend_schema_field({"type": "string", "description": 'Always "removed".'})
    def get_status(self, result):
        return CompanyMembership.Status.REMOVED
