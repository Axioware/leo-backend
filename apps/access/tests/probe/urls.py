from django.urls import include, path
from rest_framework.routers import SimpleRouter

from apps.common.drf import COMPANY_URL_PREFIX

from . import views

router = SimpleRouter()
router.register("job-roles", views.JobRoleViewSet, basename="probe-job-roles")
router.register("overridden", views.OverriddenQuerysetViewSet, basename="probe-overridden")
router.register("members", views.NestedLookupViewSet, basename="probe-members")

company_patterns = [
    path("scope-level/", views.ScopeLevelView.as_view(), name="probe-scope-level"),
    path("all-of/", views.AllOfView.as_view(), name="probe-all-of"),
    path("member-only/", views.MemberOnlyView.as_view(), name="probe-member-only"),
    path("related/", views.RelatedProbeView.as_view(), name="probe-related"),
    path("choices/", views.ChoicesView.as_view(), name="probe-choices"),
    path("count/", views.QueryCountView.as_view(), name="probe-count"),
    *router.urls,
]

urlpatterns = [path(COMPANY_URL_PREFIX, include(company_patterns))]
