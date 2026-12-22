"""
Read-only shapes of a person's OWN workspace context (Stage 10, step 5), shared by
GET /api/v1/auth/me/workspaces/ (apps.authn) and GET /api/v1/companies/{id}/me/ (apps.access).
They describe the caller's own membership only: nothing here exposes another member's access.
"""

from rest_framework import serializers

from .models import Company, CompanyMembership


class JobRoleBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.CharField(read_only=True)


class CompanyBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(choices=Company.Status.values, read_only=True)
    timezone = serializers.CharField(read_only=True)


class OwnMembershipSerializer(serializers.Serializer):
    """The caller's own membership. Needs ``active_job_roles`` on the instance (active roles, by name)."""

    id = serializers.UUIDField(read_only=True)
    access_level = serializers.ChoiceField(choices=CompanyMembership.AccessLevel.values, read_only=True)
    joined_at = serializers.DateTimeField(read_only=True, allow_null=True)
    job_roles = JobRoleBriefSerializer(source="active_job_roles", many=True, read_only=True)


class WorkspaceSerializer(serializers.Serializer):
    """One workspace the caller can open, built from their ACTIVE membership."""

    id = serializers.UUIDField(source="company.id", read_only=True)
    name = serializers.CharField(source="company.name", read_only=True)
    slug = serializers.CharField(source="company.slug", read_only=True)
    status = serializers.ChoiceField(choices=Company.Status.values, source="company.status", read_only=True)
    timezone = serializers.CharField(source="company.timezone", read_only=True)
    membership = OwnMembershipSerializer(source="*", read_only=True)


class MemberBasicSerializer(serializers.Serializer):
    """
    A teammate as every active member of the company sees them: name and active job roles. The
    membership id identifies them. Email, access level, dates and permissions are shown only to
    members allowed to manage access (MemberAccess).
    """

    # Stage 10, step 7. Needs ``active_job_roles`` on the instance (accounts.services.active_members).
    id = serializers.UUIDField(read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    full_name = serializers.CharField(source="user.get_full_name", read_only=True)
    job_roles = JobRoleBriefSerializer(source="active_job_roles", many=True, read_only=True)


# --- job roles API (Stage 11.1) -------------------------------------------------------------------


class JobRoleSerializer(serializers.Serializer):
    """One of the company's job roles (GET /api/v1/companies/{id}/job-roles/)."""

    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    slug = serializers.CharField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)


class JobRoleAssignSerializer(serializers.Serializer):
    """Body of POST .../members/{membership_id}/job-roles/: one job role of this company."""

    job_role_id = serializers.UUIDField()


class MemberJobRolesSerializer(serializers.Serializer):
    """A member's ACTIVE job roles after a change. Needs ``active_job_roles`` on the instance."""

    id = serializers.UUIDField(read_only=True)
    job_roles = JobRoleBriefSerializer(source="active_job_roles", many=True, read_only=True)
