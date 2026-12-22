"""Mounted under api/v1/companies/<uuid:company_id>/."""

from django.urls import path

from .views import CompanyMeView, JobRoleViewSet, MemberJobRoleDetailView, MemberJobRoleView, MemberViewSet

members = MemberViewSet.as_view

urlpatterns = [
    path("me/", CompanyMeView.as_view(), name="company-me"),
    path("members/", members({"get": "list"}), name="member-list"),
    path("members/<uuid:membership_id>/", members({"get": "retrieve"}), name="member-detail"),
    # Stage 11.1
    path("job-roles/", JobRoleViewSet.as_view({"get": "list"}), name="job-role-list"),
    path("members/<uuid:membership_id>/job-roles/", MemberJobRoleView.as_view(), name="member-job-roles"),
    path(
        "members/<uuid:membership_id>/job-roles/<uuid:job_role_id>/",
        MemberJobRoleDetailView.as_view(),
        name="member-job-role",
    ),
]
