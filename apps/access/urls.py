"""Mounted under api/v1/companies/<uuid:company_id>/."""

from django.urls import path

from .views import CompanyMeView, MemberViewSet

members = MemberViewSet.as_view

urlpatterns = [
    path("me/", CompanyMeView.as_view(), name="company-me"),
    path("members/", members({"get": "list"}), name="member-list"),
    path("members/<uuid:membership_id>/", members({"get": "retrieve"}), name="member-detail"),
]
