"""Mounted under api/v1/invitations/. Token endpoints: no company in the URL."""

from django.urls import path

from .views import InvitationAcceptView, InvitationPreviewView

urlpatterns = [
    path("preview/", InvitationPreviewView.as_view(), name="invitation-preview"),
    path("accept/", InvitationAcceptView.as_view(), name="invitation-accept"),
]
