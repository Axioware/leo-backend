"""Company routes of the availability app, under /api/v1/companies/{company_id}/."""

from django.urls import path

from .views import (
    MemberAvailabilityView,
    MemberTimeOffCancelView,
    MemberTimeOffDetailView,
    MemberTimeOffListView,
    MemberUnavailableView,
)

urlpatterns = [
    # Stage 11.4 Phase 2b
    path("members/<uuid:membership_id>/availability/", MemberAvailabilityView.as_view(), name="member-availability"),
    path(
        "members/<uuid:membership_id>/availability/unavailable/",
        MemberUnavailableView.as_view(),
        name="member-availability-unavailable",
    ),
    # Stage 11.4 Phase 2c
    path("members/<uuid:membership_id>/time-off/", MemberTimeOffListView.as_view(), name="member-time-off"),
    path(
        "members/<uuid:membership_id>/time-off/<uuid:time_off_id>/",
        MemberTimeOffDetailView.as_view(),
        name="member-time-off-detail",
    ),
    path(
        "members/<uuid:membership_id>/time-off/<uuid:time_off_id>/cancel/",
        MemberTimeOffCancelView.as_view(),
        name="member-time-off-cancel",
    ),
]
