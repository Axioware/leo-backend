"""
Stage 11.3: the member removal wizard.

    GET  /api/v1/companies/{company_id}/members/{membership_id}/removal/   the preview (Phase 1)
    POST /api/v1/companies/{company_id}/members/{membership_id}/removal/   confirm it (Phase 2)

For Admins only (D2: only an Admin removes a member). Anyone else gets 403 ``not_authorized``
before the body is read or the member looked up. The usual tenant rules apply first:
non-members and former members get 404, a suspended company 403. The target must be an ACTIVE
membership of this company. A disabled account is accepted (D6); pending, removed, unknown and
other-company memberships get 404 ``member_not_found``.

POST takes a JSON body only: ``expected_version`` and ``sent_invitations`` (``revoke``, the
default, or ``take_over``). The answer lists ids only, never an invitation link. POST errors, all ``{"detail", "code"}`` with
``Cache-Control: no-store``:
  * 400: ``invalid_request``, ``unknown_field``, ``invalid_handover`` (the body); ``last_admin``
    and any other refusal of the services, among them ``permission_retired`` and
    ``unknown_permission`` when an invitation cannot be taken over;
  * 403: ``not_authorized``, ``cannot_edit_self``, ``actor_inactive``, ``only_admin_manages_admin``,
    ``company_suspended`` (a suspension that committed while the removal waited for the lock);
  * 404: ``member_not_found``;
  * 409: ``stale_removal_plan`` (what the member holds changed since the preview).
Two keep DRF's standard body (``{"detail"}`` only): 415 for a body that is not JSON (an Admin's
request; anyone else is refused 403 before the body is read), and the tenant check's 403 for a
company already suspended when the request arrives.
"""

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from apps.access.actors import Actor
from apps.access.drf_permissions import MEMBER_ONLY
from apps.access.drf_views import CompanyAPIView
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.views import ERROR
from apps.accounts.models import CompanyMembership
from apps.common.drf import NoStoreMixin

from .removal import remove_member, removable_member, removal_preview
from .serializers import (
    ACCEPTED_SENT_INVITATION_OPTIONS,
    RemovalPreviewSerializer,
    RemovalRequestSerializer,
    RemovalResultSerializer,
)

REQUEST_FIELDS = {"expected_version", "sent_invitations"}
NOT_FOUND_CODES = {"member_not_found"}
CONFLICT_CODES = {"stale_removal_plan"}


def _error(detail, code, http):
    return Response({"detail": detail, "code": code}, status=http)


class _RemovalErrorsMixin:
    """AccessDenied -> 403; AccessValidationError -> 404 / 409 for their codes, else 400."""

    def handle_exception(self, exc):
        if isinstance(exc, AccessDenied):
            return _error(exc.message, exc.code, status.HTTP_403_FORBIDDEN)
        if isinstance(exc, AccessValidationError):
            if exc.code in NOT_FOUND_CODES:
                http = status.HTTP_404_NOT_FOUND
            elif exc.code in CONFLICT_CODES:
                http = status.HTTP_409_CONFLICT
            else:
                http = status.HTTP_400_BAD_REQUEST
            return _error(exc.messages[0], exc.code, http)
        return super().handle_exception(exc)


def _not_an_admin(request):
    if request.membership.access_level != CompanyMembership.AccessLevel.ADMIN:
        return _error("Only Admins can remove members.", "not_authorized", status.HTTP_403_FORBIDDEN)
    return None


def _invalid_body(body):
    """The 400 response for a body that is not a valid removal request, or None."""
    if not isinstance(body, dict):
        return _error("Send a JSON object with expected_version.", "invalid_request", status.HTTP_400_BAD_REQUEST)
    if set(body) - REQUEST_FIELDS:
        return _error("Only expected_version and sent_invitations can be sent.", "unknown_field",
                      status.HTTP_400_BAD_REQUEST)
    version = body.get("expected_version")
    if not isinstance(version, str) or not RemovalRequestSerializer(data={"expected_version": version}).is_valid():
        return _error("expected_version must be the preview's version (64 hexadecimal characters).",
                      "invalid_request", status.HTTP_400_BAD_REQUEST)
    if "sent_invitations" in body:
        choice = body["sent_invitations"]
        if not isinstance(choice, str):
            return _error("sent_invitations must be text.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if choice not in ACCEPTED_SENT_INVITATION_OPTIONS:
            return _error("sent_invitations must be revoke or take_over.", "invalid_handover",
                          status.HTTP_400_BAD_REQUEST)
    return None


class MemberRemovalView(NoStoreMixin, _RemovalErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # plus the Admin check of every method
    parser_classes = [JSONParser]  # a JSON object only: no form or multipart bodies

    @extend_schema(responses={200: RemovalPreviewSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, membership_id):
        """What the member holds, the handover choices, and the version a removal must confirm."""
        refused = _not_an_admin(request)
        if refused:
            return refused
        target = removable_member(request.company.pk, membership_id)
        if target is None:
            return _error("No such member.", "member_not_found", status.HTTP_404_NOT_FOUND)
        return Response(RemovalPreviewSerializer(removal_preview(request.membership, target)).data)

    @extend_schema(
        request=RemovalRequestSerializer,
        responses={200: RemovalResultSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ERROR},
    )
    def post(self, request, company_id, membership_id):
        """
        Remove the member as previewed: their access ends now. The pending invitations they sent
        are revoked, or taken over by you (new links emailed after the removal is saved).
        """
        refused = _not_an_admin(request) or _invalid_body(request.data)
        if refused:
            return refused
        data = RemovalRequestSerializer(data=request.data)
        data.is_valid(raise_exception=True)  # already checked above; never raises here
        result = remove_member(
            Actor.api(request.membership), request.company.pk, membership_id,
            expected_version=data.validated_data["expected_version"],
            sent_invitations=data.validated_data["sent_invitations"],
        )
        return Response(RemovalResultSerializer(result).data)
