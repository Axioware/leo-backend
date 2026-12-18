"""
Invitations API.

Company side, under /api/v1/companies/{company_id}/invitations/ (``team.invites``):
list the pending invites, send, resend (a fresh link), cancel. Public side, under
/api/v1/invitations/: preview and accept by token. The public endpoints are
throttled and never reveal more than the token holder is entitled to know.
"""

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.access.actors import Actor
from apps.access.drf_views import CompanyGenericViewSet
from apps.access.exceptions import AccessDenied, AccessValidationError

from . import services
from .models import Invitation
from .serializers import (
    AcceptedSerializer,
    AcceptSerializer,
    CreatedInvitationSerializer,
    InvitationCreateSerializer,
    InvitationSerializer,
    PreviewSerializer,
    TokenSerializer,
)

NOT_FOUND = {"invitation_not_found", "company_not_found"}
GONE = {"invitation_used", "invitation_revoked", "invitation_expired"}
CONFLICT = {
    "duplicate_invitation", "already_member", "invitation_not_pending",
    "inviter_not_authorized", "invitation_cannot_be_applied",
}
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class ErrorMapping:
    """Service errors -> HTTP, in one place. Messages carry no token, digest or address."""

    def handle_exception(self, exc):
        if isinstance(exc, AccessValidationError):
            code = exc.code
            http = (
                status.HTTP_404_NOT_FOUND if code in NOT_FOUND
                else status.HTTP_410_GONE if code in GONE
                else status.HTTP_409_CONFLICT if code in CONFLICT
                else status.HTTP_400_BAD_REQUEST
            )
            return Response({"detail": exc.messages[0], "code": code}, status=http)
        if isinstance(exc, AccessDenied):
            http = (
                status.HTTP_401_UNAUTHORIZED if exc.code == "login_required"
                else status.HTTP_403_FORBIDDEN
            )
            return Response({"detail": exc.message, "code": exc.code}, status=http)
        return super().handle_exception(exc)


def present(invitation_id, result=None, http=status.HTTP_200_OK):
    invitation = (
        Invitation.objects.select_related("invited_by__user")
        .prefetch_related("job_role_links__job_role")
        .get(pk=invitation_id)
    )
    if result is None:
        return Response(InvitationSerializer(invitation).data, status=http)
    invitation.invite_url = result.link
    return Response(CreatedInvitationSerializer(invitation).data, status=http, headers=NO_STORE)


class InvitationViewSet(ErrorMapping, CompanyGenericViewSet):
    queryset = Invitation.objects.all()
    serializer_class = InvitationSerializer
    lookup_url_kwarg = "invitation_id"
    permission_required = services.PERMISSION

    def _actor(self):
        return Actor.api(self.request.membership)

    @extend_schema(responses=InvitationSerializer(many=True))
    def list(self, request, company_id=None):
        """Pending invites: sent, not accepted, not expired, not cancelled."""
        queryset = services.pending_invitations(request.company.pk)
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(InvitationSerializer(page, many=True).data)

    @extend_schema(responses=InvitationSerializer)
    def retrieve(self, request, company_id=None, invitation_id=None):
        invitation = self.get_object()
        return present(invitation.pk)

    @extend_schema(request=InvitationCreateSerializer, responses={201: CreatedInvitationSerializer})
    def create(self, request, company_id=None):
        serializer = InvitationCreateSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        result = services.create_invitation(
            self._actor(), request.company.pk, data["email"],
            access_level=data["access_level"], job_roles=data["job_role_ids"],
            permissions=data["permissions"],
        )
        return present(result.invitation.pk, result, status.HTTP_201_CREATED)

    @extend_schema(request=None, responses={200: CreatedInvitationSerializer})
    def resend(self, request, company_id=None, invitation_id=None):
        result = services.resend_invitation(self._actor(), request.company.pk, invitation_id)
        return present(result.invitation.pk, result)

    @extend_schema(responses={204: None})
    def destroy(self, request, company_id=None, invitation_id=None):
        services.revoke_invitation(self._actor(), request.company.pk, invitation_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PublicInvitationView(ErrorMapping, APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "invitation_token"


class InvitationPreviewView(PublicInvitationView):
    @extend_schema(request=TokenSerializer, responses=PreviewSerializer)
    def post(self, request):
        serializer = TokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        preview = services.preview_invitation(serializer.validated_data["token"])
        return Response(PreviewSerializer(preview).data, headers=NO_STORE)


class InvitationAcceptView(PublicInvitationView):
    @extend_schema(request=AcceptSerializer, responses=AcceptedSerializer)
    def post(self, request):
        serializer = AcceptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user if request.user and request.user.is_authenticated else None
        membership = services.accept_invitation(
            data["token"], user=user, password=data.get("password", ""),
            first_name=data["first_name"], last_name=data["last_name"],
        )
        return Response(
            AcceptedSerializer({
                "company_id": membership.company_id, "membership_id": membership.pk,
                "status": membership.status, "access_level": membership.access_level,
            }).data,
            status=status.HTTP_201_CREATED, headers=NO_STORE,
        )
