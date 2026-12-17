"""Test-only views. Stand-ins for future endpoints; JobRole is just a company-owned model."""

from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.access.drf_permissions import MEMBER_ONLY
from apps.access.drf_views import (
    CompanyAPIView,
    CompanyGenericViewSet,
    CompanyModelViewSet,
)
from apps.accounts.models import CompanyMembership, JobRole
from apps.access.models import Permission
from apps.common.drf import scope

from .serializers import (
    JobRoleSerializer,
    RelatedProbeSerializer,
    WritableCompanySerializer,
)

# NOTE: leads.edit (not leads.scope=all) guards updates: a User with scope "own"
# must still be able to edit. Ownership is a separate, later layer.
CRUD = {
    "list": "leads.view",
    "retrieve": "leads.view",
    "create": "leads.create",
    "update": "leads.edit",
    "partial_update": "leads.edit",
    "destroy": "leads.delete",
}


class JobRoleViewSet(CompanyModelViewSet):
    queryset = JobRole.objects.all()
    serializer_class = JobRoleSerializer
    filterset_fields = ["is_active"]
    permission_required = {**CRUD, "names": "leads.view"}

    @action(detail=False, methods=["get"])
    def names(self, request, company_id=None):
        # Custom actions must use the explicit scope() helper.
        qs = scope(JobRole.objects.all(), self)
        return Response(sorted(qs.values_list("name", flat=True)))


class OverriddenQuerysetViewSet(CompanyModelViewSet):
    """Overrides get_queryset WITHOUT scoping and without super(): must still be scoped."""

    serializer_class = JobRoleSerializer
    permission_required = CRUD

    def get_queryset(self):
        return JobRole.objects.all()


class NestedLookupViewSet(CompanyGenericViewSet):
    """Company reached through a relation (MembershipJobRole.company is not used)."""

    queryset = CompanyMembership.objects.all()
    company_lookup = "company_id"
    permission_required = {"list": "leads.view"}

    def list(self, request, company_id=None):
        return Response(sorted(str(m.pk) for m in self.filter_queryset(self.get_queryset())))


class ScopeLevelView(CompanyAPIView):
    permission_required = {"get": ("leads.scope", "all"), "post": "leads.edit"}

    def get(self, request, company_id=None):
        return Response({"ok": True})

    def post(self, request, company_id=None):
        return Response({"ok": True})


class AllOfView(CompanyAPIView):
    permission_required = ["leads.view", "leads.edit"]

    def get(self, request, company_id=None):
        return Response({"ok": True})

    def put(self, request, company_id=None):
        return Response({"ok": True})


class MemberOnlyView(CompanyAPIView):
    permission_required = MEMBER_ONLY

    def get(self, request, company_id=None):
        return Response(
            {
                "company": str(request.company.pk),
                "membership": str(request.membership.pk),
                "user": str(request.user.pk),
                "tenant_company": str(request.tenant.company_id),
            }
        )

    def post(self, request, company_id=None):
        # Echoes what a hostile client sent: only the URL company may count.
        return Response({"company": str(request.company.pk), "body": request.data})


class RelatedProbeView(CompanyAPIView):
    permission_required = {"post": "leads.create"}

    def post(self, request, company_id=None):
        serializer = RelatedProbeSerializer(data=request.data, context={"request": request, "view": self})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return Response(
            {"job_role": str(data["job_role"].pk), "n": len(data.get("job_roles", []))}
        )


class ChoicesView(CompanyAPIView):
    permission_required = {"get": "leads.view"}

    def get(self, request, company_id=None):
        serializer = RelatedProbeSerializer(context={"request": request, "view": self})
        return Response(sorted(str(k) for k in serializer.fields["job_role"].get_choices()))


class QueryCountView(CompanyAPIView):
    permission_required = {"get": "leads.view"}

    def get(self, request, company_id=None):
        return Response({"ok": True})


# --- deliberately misconfigured views (used by urls_bad / failure tests) --------

class NoDeclarationView(CompanyAPIView):
    def get(self, request, company_id=None):
        return Response({"leak": True})


class MissingActionViewSet(CompanyModelViewSet):
    queryset = JobRole.objects.all()
    serializer_class = JobRoleSerializer
    permission_required = {"list": "leads.view", "retrieve": "leads.view"}  # no create/destroy...


class UnknownCodeView(CompanyAPIView):
    permission_required = "leads.nope"

    def get(self, request, company_id=None):
        return Response({"leak": True})


class BadMinimumView(CompanyAPIView):
    permission_required = ("leads.scope", "galaxy")

    def get(self, request, company_id=None):
        return Response({"leak": True})


class MinimumOnBooleanView(CompanyAPIView):
    permission_required = ("leads.view", "all")

    def get(self, request, company_id=None):
        return Response({"leak": True})


class EmptyListView(CompanyAPIView):
    permission_required = []

    def get(self, request, company_id=None):
        return Response({"leak": True})


class BadLookupViewSet(CompanyModelViewSet):
    queryset = JobRole.objects.all()
    serializer_class = JobRoleSerializer
    company_lookup = "nonexistent"
    permission_required = CRUD


class NoCompanyModelViewSet(CompanyModelViewSet):
    queryset = Permission.objects.all()  # the global catalog has no company
    serializer_class = serializers.Serializer
    permission_required = CRUD


class StrippedClassesView(CompanyAPIView):
    permission_classes = [IsAuthenticated]
    permission_required = "leads.view"

    def get(self, request, company_id=None):
        return Response({"leak": True})


class WritableCompanyViewSet(CompanyModelViewSet):
    queryset = JobRole.objects.all()
    serializer_class = WritableCompanySerializer
    permission_required = CRUD
