"""Mounted under api/v1/companies/<uuid:company_id>/."""

from django.urls import path

from .views import InvitationViewSet

view = InvitationViewSet.as_view

urlpatterns = [
    path("invitations/", view({"get": "list", "post": "create"}), name="invitation-list"),
    path(
        "invitations/<uuid:invitation_id>/",
        view({"get": "retrieve", "delete": "destroy"}),
        name="invitation-detail",
    ),
    path(
        "invitations/<uuid:invitation_id>/resend/",
        view({"post": "resend"}),
        name="invitation-resend",
    ),
]
