"""
Stage D2.2c-3 H5: the company's hand-off defaults (LEO "Settings, Deals").

    GET   /api/v1/companies/{company_id}/settings/deals/handoff-defaults/
    PATCH /api/v1/companies/{company_id}/settings/deals/handoff-defaults/

Both need ``settings.deals`` (an Admin permission a User may be granted individually; never Read
Only). The usual tenant rules come first: non-members get 404, a suspended company 403. PATCH takes
a JSON object with ``dispo`` and / or ``tc`` (a membership id, or null to clear) and answers with
the same body as GET. Rules and locking: ``apps.deal_settings.handoff``.

Errors are ``{"detail", "code"}`` with ``Cache-Control: no-store``:
  * 400 ``invalid_request`` (not a JSON object), ``unknown_field``, ``handoff_defaults_invalid``
    with ``fields`` ({"dispo" | "tc": [{"code"}]});
  * 403 ``not_authorized``, ``company_suspended``.
"""

import uuid

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from apps.access.actors import Actor
from apps.access.drf_permissions import effective_permissions
from apps.access.drf_views import CompanyAPIView
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.views import ERROR
from apps.common.drf import NoStoreMixin

from . import handoff
from .serializers import HandoffDefaultsInvalidSerializer, HandoffDefaultsPatchSerializer, HandoffDefaultsSerializer


def _error(detail, code, http, **extra):
    return Response({"detail": detail, "code": code, **extra}, status=http)


class HandoffDefaultsView(NoStoreMixin, CompanyAPIView):
    permission_required = {"get": handoff.MANAGE, "patch": handoff.MANAGE}
    parser_classes = [JSONParser]

    def handle_exception(self, exc):
        if isinstance(exc, handoff.HandoffDefaultsInvalid):
            return _error(exc.messages[0], exc.code, status.HTTP_400_BAD_REQUEST, fields=exc.fields)
        if isinstance(exc, AccessDenied):
            return _error(exc.message, exc.code, status.HTTP_403_FORBIDDEN)
        if isinstance(exc, AccessValidationError):
            return _error(exc.messages[0], exc.code, status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)

    @extend_schema(responses={200: HandoffDefaultsSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id):
        """The company's default Dispo and TC, each with whether the member is still eligible."""
        return Response(HandoffDefaultsSerializer(handoff.settings_of(request.company.pk)).data)

    @extend_schema(
        request=HandoffDefaultsPatchSerializer,
        responses={200: HandoffDefaultsSerializer, 400: HandoffDefaultsInvalidSerializer, 403: ERROR, 404: ERROR},
    )
    def patch(self, request, company_id):
        """Set or clear the default Dispo and / or TC (Settings: Deals). Null clears."""
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        unknown = sorted(set(body) - set(handoff.FIELDS))
        if unknown:
            return _error(f"Unknown field(s): {', '.join(unknown)}.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        changes, invalid = {}, {}
        for name, value in body.items():
            if value is None:
                changes[name] = None
                continue
            try:
                changes[name] = uuid.UUID(value) if isinstance(value, str) else None
            except ValueError:
                changes[name] = None
            if changes[name] is None:
                invalid[name] = "invalid"
        if invalid:
            raise handoff.HandoffDefaultsInvalid(invalid)
        handoff.update_defaults(Actor.api(request.membership), request.company.pk,
                                effective_permissions(request, request.tenant), changes)
        return Response(HandoffDefaultsSerializer(handoff.settings_of(request.company.pk)).data)
