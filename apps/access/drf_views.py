"""
Mandatory base classes for every company-scoped endpoint.

They fix ``permission_classes`` to [IsActiveCompanyMember, HasCompanyPermission],
verify on every request that nobody removed either, and switch metadata off so
OPTIONS exposes no field or choice information.

(These live in ``access`` rather than ``common`` because they combine tenancy
with permission checks; ``common`` never imports ``access``.)
"""

from django.core.exceptions import ImproperlyConfigured
from rest_framework import generics, viewsets
from rest_framework.views import APIView

from apps.common.drf import CompanyScopedQuerysetMixin, IsActiveCompanyMember

from .drf_permissions import HasCompanyPermission


class CompanyViewMixin:
    permission_classes = [IsActiveCompanyMember, HasCompanyPermission]
    permission_required = None  # every subclass must declare it
    metadata_class = None  # OPTIONS: membership check, then no metadata

    def initial(self, request, *args, **kwargs):
        classes = [type(p) for p in self.get_permissions()]
        for required in (IsActiveCompanyMember, HasCompanyPermission):
            if not any(issubclass(c, required) for c in classes):
                raise ImproperlyConfigured(
                    f"{type(self).__name__} must keep {required.__name__} in "
                    "permission_classes."
                )
        super().initial(request, *args, **kwargs)


class CompanyAPIView(CompanyViewMixin, APIView):
    pass


class CompanyGenericAPIView(CompanyViewMixin, CompanyScopedQuerysetMixin, generics.GenericAPIView):
    pass


class CompanyGenericViewSet(CompanyViewMixin, CompanyScopedQuerysetMixin, viewsets.GenericViewSet):
    pass


class CompanyModelViewSet(CompanyViewMixin, CompanyScopedQuerysetMixin, viewsets.ModelViewSet):
    pass


class CompanyReadOnlyModelViewSet(
    CompanyViewMixin, CompanyScopedQuerysetMixin, viewsets.ReadOnlyModelViewSet
):
    pass
