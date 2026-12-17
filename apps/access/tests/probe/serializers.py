"""Test-only serializers (never imported by application code)."""

from rest_framework import serializers

from apps.accounts.models import JobRole
from apps.common.drf import CompanyScopedRelatedField, CompanyScopedSerializerMixin


class JobRoleSerializer(CompanyScopedSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = JobRole
        fields = ("id", "name", "slug", "is_active")
        read_only_fields = ("id",)


class WritableCompanySerializer(CompanyScopedSerializerMixin, serializers.ModelSerializer):
    """Deliberately wrong: lets a client set the company."""

    class Meta:
        model = JobRole
        fields = ("id", "name", "slug", "company")


class RelatedProbeSerializer(serializers.Serializer):
    job_role = CompanyScopedRelatedField(queryset=JobRole.objects.all())
    job_roles = CompanyScopedRelatedField(
        queryset=JobRole.objects.all(), many=True, required=False
    )
    optional = CompanyScopedRelatedField(
        queryset=JobRole.objects.all(), required=False, allow_null=True
    )
