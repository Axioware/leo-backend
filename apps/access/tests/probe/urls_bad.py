"""Misconfigured routes. Never mounted by the application."""

from django.urls import include, path
from rest_framework.routers import SimpleRouter

from apps.common.drf import COMPANY_URL_PREFIX

from . import bare, views

router = SimpleRouter()
router.register("missing-action", views.MissingActionViewSet, basename="bad-missing-action")
router.register("bad-lookup", views.BadLookupViewSet, basename="bad-lookup")
router.register("no-company", views.NoCompanyModelViewSet, basename="bad-no-company")
router.register("writable-company", views.WritableCompanyViewSet, basename="bad-writable")
router.register("bare-viewset", bare.BareViewSet, basename="bad-bare-viewset")

company_patterns = [
    path("no-declaration/", views.NoDeclarationView.as_view()),
    path("unknown-code/", views.UnknownCodeView.as_view()),
    path("bad-minimum/", views.BadMinimumView.as_view()),
    path("minimum-on-boolean/", views.MinimumOnBooleanView.as_view()),
    path("empty-list/", views.EmptyListView.as_view()),
    path("stripped/", views.StrippedClassesView.as_view()),
    path("bare-view/", bare.BareAPIView.as_view()),
    *router.urls,
]

urlpatterns = [
    path(COMPANY_URL_PREFIX, include(company_patterns)),
    # routed WITHOUT the company kwarg
    path("no-company-kwarg/", views.QueryCountView.as_view()),
]
