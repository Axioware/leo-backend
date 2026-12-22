"""
The caller's own context inside one workspace (Stage 10, step 5):

    GET /api/v1/companies/{company_id}/me/

returns the company, the caller's OWN membership (access level, active job roles) and the caller's
OWN effective permissions. Any active member may read their own; nothing here exposes another
member's access (that is the members list's business, with its own permission). The tenant rules
are the usual ones: non-members, pending and removed members get 404, a suspended company 403.

The permissions come from ``drf_permissions.effective_permissions``, the very call the permission
check uses (``apps.access.resolver.get_effective``, once per request): there is no second
calculation, so what the interface hides can never drift from what the server enforces. Hiding a
button stays cosmetic; every endpoint keeps checking.
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, PolymorphicProxySerializer, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.response import Response

from apps.accounts.models import JobRole
from apps.accounts.serializers import (
    JobRoleAssignSerializer,
    JobRoleSerializer,
    MemberBasicSerializer,
    MemberJobRolesSerializer,
)
from apps.accounts.services import (
    active_job_roles,
    active_members,
    assign_member_job_role,
    company_job_roles,
    unassign_member_job_role,
)
from apps.common.drf import NoStoreMixin, get_tenant

from . import resolver
from .actors import Actor
from .drf_permissions import MEMBER_ONLY, effective_permissions
from .drf_views import CompanyAPIView, CompanyReadOnlyModelViewSet
from .exceptions import AccessDenied, AccessValidationError
from .serializers import CompanyContextSerializer, MemberAccessSerializer


class CompanyMeView(NoStoreMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY

    @extend_schema(responses=CompanyContextSerializer)
    def get(self, request, company_id):
        membership = request.membership  # this request's, from the tenant check
        membership.active_job_roles = active_job_roles(membership)
        effective = effective_permissions(request, request.tenant)
        context = {"company": request.company, "membership": membership, "permissions": dict(effective.values)}
        return Response(CompanyContextSerializer(context).data)


MANAGE_ACCESS = "team.manage_access"


def _member_schema(many=False):
    return PolymorphicProxySerializer(
        component_name="CompanyMember",
        serializers=[MemberBasicSerializer, MemberAccessSerializer],
        resource_type_field_name=None,
        many=many,
    )


class MemberViewSet(NoStoreMixin, CompanyReadOnlyModelViewSet):
    """
    The company's members (Stage 10, step 7), for any active member:

        GET /api/v1/companies/{company_id}/members/
        GET /api/v1/companies/{company_id}/members/{membership_id}/

    Only ACTIVE memberships of ACTIVE accounts, ordered like Teams, 25 a page. Everybody gets the
    basic fields; a caller whose effective permissions (this request's, from the same resolver call
    the permission check makes) include team.manage_access also gets email, access level, dates
    and each member's effective permissions. The basic serializer has no sensitive field at all:
    nothing is serialized and then hidden. The caller's own row follows the same rule. Read only.
    """

    permission_required = MEMBER_ONLY
    lookup_url_kwarg = "membership_id"
    filter_backends = []  # nothing selects rows but the company in the URL
    queryset = active_members(None)  # replaced per request in get_queryset; keeps the model known

    def get_queryset(self):
        return self._scoped(active_members(get_tenant(self.request, self).company_id))

    def _manages_access(self):
        return effective_permissions(self.request, get_tenant(self.request, self)).allows(MANAGE_ACCESS)

    def _serialize(self, memberships, many):
        if not self._manages_access():
            return MemberBasicSerializer(memberships, many=many).data
        rows = memberships if many else [memberships]
        permissions = {pk: dict(e.values) for pk, e in resolver.get_effective_many(rows).items()}
        return MemberAccessSerializer(memberships, many=many, context={"permissions": permissions}).data

    @extend_schema(responses=_member_schema(many=True))
    def list(self, request, company_id=None):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(self._serialize(page, many=True))

    @extend_schema(responses=_member_schema())
    def retrieve(self, request, company_id=None, membership_id=None):
        return Response(self._serialize(self.get_object(), many=False))


# --- job roles (Stage 11.1) -----------------------------------------------------------------------
#
#     GET    /api/v1/companies/{company_id}/job-roles/                                   any member
#     POST   /api/v1/companies/{company_id}/members/{membership_id}/job-roles/           see below
#     DELETE /api/v1/companies/{company_id}/members/{membership_id}/job-roles/{job_role_id}/
#
# Changes are authorized by the service under the company lock with the access rules (Admin or
# team.manage_access; never yourself; only an Admin for an Admin), so the view only needs an
# active member. Job roles grant nothing. Creating, renaming and deactivating roles is not here.

ERROR = inline_serializer("Error", {"detail": serializers.CharField(), "code": serializers.CharField()})
NOT_FOUND_CODES = {"member_not_found", "job_role_not_found", "job_role_not_assigned"}


def _error(detail, code, http):
    return Response({"detail": detail, "code": code}, status=http)


class _ServiceErrorsMixin:
    """AccessDenied -> 403; AccessValidationError -> 404 for the not-found codes, else 400."""

    def handle_exception(self, exc):
        if isinstance(exc, AccessDenied):
            return _error(exc.message, exc.code, status.HTTP_403_FORBIDDEN)
        if isinstance(exc, AccessValidationError):
            http = status.HTTP_404_NOT_FOUND if exc.code in NOT_FOUND_CODES else status.HTTP_400_BAD_REQUEST
            return _error(exc.messages[0], exc.code, http)
        return super().handle_exception(exc)


class JobRoleViewSet(NoStoreMixin, _ServiceErrorsMixin, CompanyReadOnlyModelViewSet):
    """
    The company's job roles, by name, 25 a page, for any active member. Active roles only;
    ``?include_inactive=true`` adds deactivated ones, for Admins and members holding
    team.manage_access only (others get 403), so stale assignments can be found and removed.
    """

    permission_required = MEMBER_ONLY
    serializer_class = JobRoleSerializer
    filter_backends = []
    queryset = JobRole.objects.none()  # replaced per request; keeps the model known

    def _include_inactive(self):
        raw = self.request.query_params.get("include_inactive")
        if raw is None or raw == "false":
            return False
        if raw != "true":
            raise AccessValidationError("invalid_request", "include_inactive must be true or false.")
        if not effective_permissions(self.request, get_tenant(self.request, self)).allows(MANAGE_ACCESS):
            raise AccessDenied("not_authorized", "Only members who manage access can see deactivated job roles.")
        return True

    def get_queryset(self):
        tenant = get_tenant(self.request, self)
        return self._scoped(company_job_roles(tenant.company_id, include_inactive=self._include_inactive()))

    @extend_schema(
        parameters=[OpenApiParameter(
            "include_inactive", OpenApiTypes.BOOL, description="Also deactivated roles (Admins and team.manage_access only).",
        )],
        responses={200: JobRoleSerializer(many=True), 400: ERROR, 403: ERROR},
    )
    def list(self, request, company_id=None):
        return super().list(request, company_id=company_id)


class MemberJobRoleView(NoStoreMixin, _ServiceErrorsMixin, CompanyAPIView):
    """Give one job role to, or take one from, another member of the company."""

    permission_required = MEMBER_ONLY

    def _respond(self, target, http):
        target.active_job_roles = active_job_roles(target)
        return Response(MemberJobRolesSerializer(target).data, status=http)

    @extend_schema(
        request=JobRoleAssignSerializer,
        responses={
            201: OpenApiResponse(MemberJobRolesSerializer, description="Assigned."),
            200: OpenApiResponse(MemberJobRolesSerializer, description="Already held; nothing changed."),
            400: ERROR, 403: ERROR, 404: ERROR,
        },
    )
    def post(self, request, company_id, membership_id):
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with job_role_id.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - {"job_role_id"}:
            return _error("Only job_role_id can be sent.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        data = JobRoleAssignSerializer(data=body)
        if not data.is_valid():
            return _error("job_role_id must be a job role id.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        target, created = assign_member_job_role(
            Actor.api(request.membership), request.company.pk, membership_id, data.validated_data["job_role_id"],
        )
        return self._respond(target, status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class MemberJobRoleDetailView(NoStoreMixin, _ServiceErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY

    @extend_schema(request=None, responses={204: None, 403: ERROR, 404: ERROR})
    def delete(self, request, company_id, membership_id, job_role_id):
        unassign_member_job_role(Actor.api(request.membership), request.company.pk, membership_id, job_role_id)
        return Response(status=status.HTTP_204_NO_CONTENT)
