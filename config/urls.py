"""Root URL configuration. All API routes live under /api/v1/."""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.common.drf import COMPANY_URL_PREFIX

API_PREFIX = "api/v1/"

urlpatterns = [
    path("admin/", admin.site.urls),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.teams.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.invitations.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.access.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.members.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.availability.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.pipelines.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.leads.urls")),
    path(f"{API_PREFIX}{COMPANY_URL_PREFIX}", include("apps.deal_settings.urls")),
    path(f"{API_PREFIX}invitations/", include("apps.invitations.public_urls")),
    path(f"{API_PREFIX}auth/", include("apps.authn.urls")),
    # OpenAPI schema and Swagger UI
    path(f"{API_PREFIX}schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        f"{API_PREFIX}docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
]
