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
    active_member,
    active_members,
    assign_member_job_role,
    company_job_roles,
    unassign_member_job_role,
)
from apps.common.drf import NoStoreMixin, get_tenant

from . import registry, resolver
from .actors import Actor
from .drf_permissions import MEMBER_ONLY, effective_permissions
from .drf_views import CompanyAPIView, CompanyReadOnlyModelViewSet
from .exceptions import AccessDenied, AccessValidationError
from .services import (
    OverrideSpec,
    change_member_access_level,
    clear_member_permission_override,
    set_member_permission_override,
)
from .serializers import (
    AccessLevelChangeSerializer,
    CompanyContextSerializer,
    MemberAccessCardSerializer,
    PermissionOverrideSetSerializer,
    MemberAccessSerializer,
    PermissionDefinitionSerializer,
)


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


# --- member access management, read side (Stage 11.2, step 1) ------------------------------------
#
#     GET /api/v1/companies/{company_id}/permissions/catalog/                    any active member
#     GET /api/v1/companies/{company_id}/members/{membership_id}/access/         access managers
#
# The catalog is the permission registry itself (code, not company data). The access card shows a
# member's level, effective permissions (the resolver's) and stored overrides (D1), only to Admins
# and members whose effective permissions include team.manage_access, resolved on this request.


class PermissionCatalogView(NoStoreMixin, CompanyAPIView):
    """
    Every permission the access matrix offers, in registry order (grouped by ``module``), with its
    kind, choices, per-level defaults and grant restrictions. The same for every company and every
    member: it holds no stored data (``/me/`` already shows every member each code's value).
    """

    permission_required = MEMBER_ONLY

    @extend_schema(responses=PermissionDefinitionSerializer(many=True))
    def get(self, request, company_id):
        return Response(PermissionDefinitionSerializer(registry.all_definitions(), many=True).data)


class MemberAccessView(NoStoreMixin, _ServiceErrorsMixin, CompanyAPIView):
    """
    One member's access card, for Admins and members holding team.manage_access (others: 403
    ``not_authorized``, before the member is even looked up). Only ACTIVE members of ACTIVE accounts
    of this company; anything else is 404 ``member_not_found``. Read only; anyone allowed may also
    read their own card (editing it stays refused by the access services).
    """

    permission_required = MEMBER_ONLY

    @extend_schema(responses={200: MemberAccessCardSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, membership_id):
        if not effective_permissions(request, request.tenant).allows(MANAGE_ACCESS):
            raise AccessDenied("not_authorized", "Only members who manage access can see access cards.")
        target = active_member(request.company.pk, membership_id)
        if target is None:
            raise AccessValidationError("member_not_found", "No such member.")
        return Response(_access_card(target))


def _access_card(target):
    """The access card of ``target`` (a membership loaded for this request)."""
    effective, rows = resolver.get_effective_with_overrides(target)
    card = {
        "membership": target,
        "permissions": dict(effective.values),
        "overrides": [
            {"code": code, "effect": effect, "value": value, "retired": not is_active}
            for code, is_active, effect, value in rows
        ],
    }
    return MemberAccessCardSerializer(card).data


class MemberAccessLevelView(NoStoreMixin, _ServiceErrorsMixin, CompanyAPIView):
    """
    PUT /api/v1/companies/{company_id}/members/{membership_id}/access-level/  {"access_level": ...}

    Change another member's access level (Stage 11.2, step 2) with ``change_access_level``: the
    service authorizes under the company lock (Admin or team.manage_access; never yourself; only
    an Admin changes an Admin or makes one; a manager's grant ceiling; the last Admin stays) and
    writes one AccessChangeLog entry. The same level again is a success that writes nothing.
    Returns the member's access card as it is after the change.
    """

    permission_required = MEMBER_ONLY

    @extend_schema(
        request=AccessLevelChangeSerializer,
        responses={200: MemberAccessCardSerializer, 400: ERROR, 403: ERROR, 404: ERROR},
    )
    def put(self, request, company_id, membership_id):
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with access_level.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - {"access_level"}:
            return _error("Only access_level can be sent.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        if "access_level" not in body or not isinstance(body["access_level"], str):
            return _error("access_level is required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        data = AccessLevelChangeSerializer(data=body)
        if not data.is_valid():
            return _error("access_level must be admin, user or read_only.", "invalid_access_level",
                          status.HTTP_400_BAD_REQUEST)
        target, _ = change_member_access_level(
            Actor.api(request.membership), request.company.pk, membership_id, data.validated_data["access_level"],
        )
        return Response(_access_card(target))


class MemberPermissionOverrideView(NoStoreMixin, _ServiceErrorsMixin, CompanyAPIView):
    """
    PUT    /api/v1/companies/{company_id}/members/{membership_id}/permissions/{code}/  {"effect", "value"}
    DELETE /api/v1/companies/{company_id}/members/{membership_id}/permissions/{code}/

    Set, change or clear ONE stored override of another member (Stage 11.2, step 3) with
    ``set_permission_override`` / ``clear_permission_override``: the services authorize under the
    company lock and again under the permission locks (Admin or team.manage_access; never yourself;
    only an Admin for an Admin, who takes no overrides; a manager's grant ceiling; Admin-only grants;
    the Read Only clamp; unknown and retired permissions refused) and write one AccessChangeLog
    entry per real change. Setting what is already stored, or clearing what is not, writes nothing.
    PUT returns the member's access card; DELETE returns 204.
    """

    permission_required = MEMBER_ONLY

    @extend_schema(
        request=PermissionOverrideSetSerializer,
        responses={200: MemberAccessCardSerializer, 400: ERROR, 403: ERROR, 404: ERROR},
    )
    def put(self, request, company_id, membership_id, code):
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with effect.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - {"effect", "value"}:
            return _error("Only effect and value can be sent.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        if not isinstance(body.get("effect"), str) or not isinstance(body.get("value", ""), str):
            return _error("effect (and value) must be text.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        data = PermissionOverrideSetSerializer(data=body)
        if not data.is_valid():
            return _error("effect must be grant or deny; value at most 50 characters.", "invalid_override_value",
                          status.HTTP_400_BAD_REQUEST)
        spec = OverrideSpec(code, data.validated_data["effect"], data.validated_data["value"])
        target, _ = set_member_permission_override(Actor.api(request.membership), request.company.pk, membership_id, spec)
        return Response(_access_card(target))

    @extend_schema(request=None, responses={204: None, 400: ERROR, 403: ERROR, 404: ERROR})
    def delete(self, request, company_id, membership_id, code):
        clear_member_permission_override(Actor.api(request.membership), request.company.pk, membership_id, code)
        return Response(status=status.HTTP_204_NO_CONTENT)
