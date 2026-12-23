"""Company routes of the leads app, under /api/v1/companies/{company_id}/ (Stage L1a)."""

from django.urls import path

from .views import LeadDetailView, LeadListView

urlpatterns = [
    path("leads/", LeadListView.as_view(), name="lead-list"),
    path("leads/<uuid:lead_id>/", LeadDetailView.as_view(), name="lead-detail"),
]
