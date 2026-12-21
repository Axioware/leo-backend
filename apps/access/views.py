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

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema
from rest_framework.response import Response

from apps.accounts.serializers import MemberBasicSerializer
from apps.accounts.services import active_job_roles, active_members
from apps.common.drf import NoStoreMixin, get_tenant

from . import resolver
from .drf_permissions import MEMBER_ONLY, effective_permissions
from .drf_views import CompanyAPIView, CompanyReadOnlyModelViewSet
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
