"""Company routes of the leads app, under /api/v1/companies/{company_id}/ (Stages L1a and L1b-1)."""

from django.urls import path

from .views import (
    LeadActivityView,
    LeadArchiveView,
    LeadDetailView,
    LeadListView,
    LeadMoveView,
    LeadUnarchiveView,
)

urlpatterns = [
    path("leads/", LeadListView.as_view(), name="lead-list"),
    path("leads/<uuid:lead_id>/", LeadDetailView.as_view(), name="lead-detail"),
    path("leads/<uuid:lead_id>/move/", LeadMoveView.as_view(), name="lead-move"),
    path("leads/<uuid:lead_id>/archive/", LeadArchiveView.as_view(), name="lead-archive"),
    path("leads/<uuid:lead_id>/unarchive/", LeadUnarchiveView.as_view(), name="lead-unarchive"),
    path("leads/<uuid:lead_id>/activity/", LeadActivityView.as_view(), name="lead-activity"),
]
