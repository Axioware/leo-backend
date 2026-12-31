"""Company routes of the deal settings app, under /api/v1/companies/{company_id}/ (D2.2c-3 H5)."""

from django.urls import path

from .views import HandoffDefaultsView

urlpatterns = [
    path("settings/deals/handoff-defaults/", HandoffDefaultsView.as_view(), name="settings-deals-handoff-defaults"),
]
