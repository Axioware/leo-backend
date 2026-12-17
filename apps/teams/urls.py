"""Mounted under api/v1/companies/<uuid:company_id>/."""

from django.urls import path

from .views import TeamViewSet

view = TeamViewSet.as_view

urlpatterns = [
    path("teams/", view({"get": "list", "post": "create"}), name="team-list"),
    path(
        "teams/unassigned-members/",
        view({"get": "unassigned_members"}),
        name="team-unassigned-members",
    ),
    path(
        "teams/<uuid:team_id>/",
        view({"get": "retrieve", "patch": "partial_update", "delete": "destroy"}),
        name="team-detail",
    ),
    path(
        "teams/<uuid:team_id>/members/",
        view({"get": "members", "post": "add_member"}),
        name="team-members",
    ),
    path(
        "teams/<uuid:team_id>/members/<uuid:membership_id>/",
        view({"delete": "remove_member"}),
        name="team-member",
    ),
]
