"""Company routes of the members app, under /api/v1/companies/{company_id}/."""

from django.urls import path

from .views import MemberRemovalView

urlpatterns = [
    # Stage 11.3
    path("members/<uuid:membership_id>/removal/", MemberRemovalView.as_view(), name="member-removal"),
]
