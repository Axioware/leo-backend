"""Mounted under api/v1/invitations/. Token endpoints: no company in the URL."""

from django.urls import path

from .views import InvitationAcceptView, InvitationPreviewView, InvitationSendLinkView

urlpatterns = [
    path("preview/", InvitationPreviewView.as_view(), name="invitation-preview"),
    path("accept/", InvitationAcceptView.as_view(), name="invitation-accept"),
    path("send-link/", InvitationSendLinkView.as_view(), name="invitation-send-link"),
]
