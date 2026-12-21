from rest_framework import serializers

from apps.accounts.models import User
from apps.common import tokens


class VerifyEmailSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=tokens.MAX_TOKEN_LENGTH, trim_whitespace=True)


class ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)


class RegisterRequestSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)


class RegisterCompleteSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=tokens.MAX_TOKEN_LENGTH, trim_whitespace=True)
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    workspace_name = serializers.CharField(max_length=255, trim_whitespace=True)
    timezone = serializers.CharField(max_length=64, required=False, default="UTC")


class RegisteredSerializer(serializers.Serializer):
    email_verified = serializers.BooleanField()
    company_id = serializers.UUIDField()
    membership_id = serializers.UUIDField()


class DetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class VerifiedSerializer(serializers.Serializer):
    email_verified = serializers.BooleanField()


class LoginSerializer(serializers.Serializer):
    # Plain CharFields: a malformed address is just another wrong credential (no format oracle).
    email = serializers.CharField(max_length=254, trim_whitespace=True)
    password = serializers.CharField(max_length=128, trim_whitespace=False)


class RefreshSerializer(serializers.Serializer):
    refresh = serializers.CharField(trim_whitespace=True)  # length is judged by the service


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()


class PasswordForgotSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)


class PasswordResetSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=tokens.MAX_TOKEN_LENGTH, trim_whitespace=True)
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)


class PasswordResetDoneSerializer(serializers.Serializer):
    password_reset = serializers.BooleanField()


class PasswordChangeSerializer(serializers.Serializer):
    current_password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)


# --- the signed-in person (Stage 10, step 5) ---------------------------------------------------------


class MeSerializer(serializers.ModelSerializer):
    """
    The signed-in account. Exactly these keys: never the password hash, the credentials version,
    the staff/superuser flags, groups or Django permissions.
    """

    full_name = serializers.CharField(source="get_full_name", read_only=True)
    email_verified = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id", "email", "first_name", "last_name", "full_name", "phone",
            "email_verified", "created_at", "last_login",
        )
        read_only_fields = fields

    def get_email_verified(self, user) -> bool:
        return user.email_verified_at is not None


class ProfileUpdateSerializer(serializers.Serializer):
    """
    Body of PATCH /api/v1/auth/me/ (documentation). ``apps.accounts.services.update_profile``
    applies every rule and refuses any other key (``email``: email_change_not_supported; anything
    else: unknown_field).
    """

    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True)


class WorkspaceCreateSerializer(serializers.Serializer):
    """Request body of POST /api/v1/auth/me/workspaces/ (documentation; the service validates)."""

    name = serializers.CharField(max_length=255)
    timezone = serializers.CharField(max_length=64, required=False, default="UTC", help_text="IANA time zone name.")
