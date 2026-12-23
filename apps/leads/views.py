"""
Stage L1a: lead endpoints, under /api/v1/companies/{company_id}/.

  GET  leads/             leads.view    the leads the member may see (``scope``), filtered, paginated
  POST leads/             leads.create  a new lead (``services.create_lead``), or the add-property
                                        choice of a duplicate phone
  GET  leads/{lead_id}/   leads.view    one lead with its contacts, properties, seats and tags

Visibility comes from ``scope`` only: an out-of-scope, deleted or other company's lead is 404
``lead_not_found``, and list filters and search run inside the visible set, so they cannot reveal
anything outside it. The usual tenant rules come first (non-members 404, suspended company 403).

List query parameters (all optional; a malformed value is 400 ``invalid_filter``):
  q            text: contact name, organisation, phone or email, street address; a number = lead number
  board, stage, vendor   ids
  temperature  hot | warm | cold | none
  archived     false (default: not archived) | true (archived only) | all
  page         page number (25 per page)

JSON bodies only. Errors are ``{"detail", "code"}`` (validation errors add ``fields``), with
``Cache-Control: no-store``:
  400 invalid_request, unknown_field, invalid_filter, intake_stage_missing, vendor_inactive,
      seat_holder_not_found, seat_holder_read_only, invalid_seat_role, not_a_duplicate, address_required,
      lead_would_be_inaccessible (the creator could not see the new lead; nothing was created)
  403 not_authorized (and the standard permission failure)
  404 lead_not_found
  409 duplicate_phone, with ``duplicates``: the matching leads the member may see (possibly none)
"""

import uuid

from django.db.models import Exists, OuterRef, Prefetch, Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from apps.access.actors import Actor
from apps.access.drf_permissions import effective_permissions
from apps.access.drf_views import CompanyAPIView
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.views import ERROR
from apps.common.drf import NoStoreMixin
from apps.contacts.models import ContactPoint
from apps.contacts.phones import normalize_phone

from . import scope
from .models import Lead, LeadContact, LeadProperty, LeadTag
from .serializers import DuplicatePhoneSerializer, LeadCardSerializer, LeadCreateSerializer, LeadDetailSerializer
from .services import DuplicatePhone, NewLead, create_lead

NOT_FOUND_CODES = {"lead_not_found"}
CREATE_FIELDS = set(LeadCreateSerializer().fields)


def _error(detail, code, http, **extra):
    return Response({"detail": detail, "code": code, **extra}, status=http)


class _LeadErrorsMixin:
    def handle_exception(self, exc):
        if isinstance(exc, DuplicatePhone):
            cards = LeadCardSerializer(_cards(Lead.objects.filter(pk__in=exc.duplicates)).order_by("number"), many=True).data
            return _error(exc.messages[0], exc.code, status.HTTP_409_CONFLICT, duplicates=cards)
        if isinstance(exc, AccessDenied):
            return _error(exc.message, exc.code, status.HTTP_403_FORBIDDEN)
        if isinstance(exc, AccessValidationError):
            http = status.HTTP_404_NOT_FOUND if exc.code in NOT_FOUND_CODES else status.HTTP_400_BAD_REQUEST
            return _error(exc.messages[0], exc.code, http)
        return super().handle_exception(exc)


def _cards(leads):
    """A lead queryset prepared for LeadCardSerializer in a fixed number of queries."""
    return leads.select_related("board", "stage", "channel", "vendor", "source").prefetch_related(
        Prefetch(
            "contact_links",
            queryset=LeadContact.objects.filter(is_primary=True).select_related("contact").prefetch_related(
                Prefetch("contact__points", queryset=ContactPoint.objects.filter(kind=ContactPoint.Kind.PHONE))
            ),
        ),
        Prefetch("property_links", queryset=LeadProperty.objects.filter(is_primary=True).select_related("property")),
        "seats",
        Prefetch("tag_links", queryset=LeadTag.objects.select_related("tag").order_by("tag__name")),
    )


def _detail(leads):
    return leads.select_related("board", "stage", "channel", "vendor", "source").prefetch_related(
        Prefetch("contact_links", queryset=LeadContact.objects.select_related("contact").prefetch_related("contact__points")),
        Prefetch("property_links", queryset=LeadProperty.objects.select_related("property")),
        "seats",
        Prefetch("tag_links", queryset=LeadTag.objects.select_related("tag").order_by("tag__name")),
    )


def _uuid(params, name):
    raw = params.get(name)
    if raw in (None, ""):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise AccessValidationError("invalid_filter", f"{name} must be an id.") from None


def _filtered(leads, params):
    for name in ("board", "stage", "vendor"):
        value = _uuid(params, name)
        if value is not None:
            leads = leads.filter(**{f"{name}_id": value})
    temperature = params.get("temperature")
    if temperature:
        if temperature not in ("hot", "warm", "cold", "none"):
            raise AccessValidationError("invalid_filter", "temperature must be hot, warm, cold or none.")
        leads = leads.filter(temperature="" if temperature == "none" else temperature)
    archived = params.get("archived", "false")
    if archived == "false":
        leads = leads.filter(archived_at__isnull=True)
    elif archived == "true":
        leads = leads.filter(archived_at__isnull=False)
    elif archived != "all":
        raise AccessValidationError("invalid_filter", "archived must be false, true or all.")
    text = (params.get("q") or "").strip()
    if text:
        if len(text) > 100:
            raise AccessValidationError("invalid_filter", "q is limited to 100 characters.")
        people = (
            Q(contact__first_name__icontains=text) | Q(contact__last_name__icontains=text)
            | Q(contact__company_name__icontains=text) | Q(contact__points__value__icontains=text)
        )
        phone = normalize_phone(text)
        if phone:
            people |= Q(contact__points__normalized_value=phone)
        match = Q(Exists(LeadContact.objects.filter(lead_id=OuterRef("pk")).filter(people))) | Q(
            Exists(LeadProperty.objects.filter(lead_id=OuterRef("pk"), property__street_address__icontains=text))
        )
        if text.isdigit() and len(text) <= 9:
            match |= Q(number=int(text))
        leads = leads.filter(match)
    return leads


class _LeadView(NoStoreMixin, _LeadErrorsMixin, CompanyAPIView):
    parser_classes = [JSONParser]

    def lead_scope(self, request):
        return scope.scope_of(effective_permissions(request, request.tenant))


FILTER_PARAMS = [
    OpenApiParameter(name, OpenApiTypes.STR, required=False)
    for name in ("q", "board", "stage", "vendor", "temperature", "archived")
]


class LeadListView(_LeadView):
    permission_required = {"get": "leads.view", "post": "leads.create"}

    @extend_schema(parameters=FILTER_PARAMS, responses={200: LeadCardSerializer(many=True), 400: ERROR, 403: ERROR})
    def get(self, request, company_id):
        """The leads you may see, newest first, as board cards / table rows."""
        leads = scope.visible_leads(request.company.pk, request.membership.pk, self.lead_scope(request))
        leads = _cards(_filtered(leads, request.query_params)).order_by("-created_at", "-number")
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(leads, request, view=self)
        return paginator.get_paginated_response(LeadCardSerializer(page, many=True).data)

    @extend_schema(
        request=LeadCreateSerializer,
        responses={
            201: LeadDetailSerializer, 200: OpenApiResponse(LeadDetailSerializer, description="add_property: the existing lead"),
            400: ERROR, 403: ERROR, 404: ERROR, 409: DuplicatePhoneSerializer,
        },
    )
    def post(self, request, company_id):
        """
        Create a lead. Only first_name is required. A phone already on a lead answers 409
        duplicate_phone and creates nothing; send on_duplicate="add_property" with duplicate_lead
        to add the address to that lead instead.
        """
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        unknown = sorted(set(body) - CREATE_FIELDS)
        if unknown:
            return _error(f"Unknown field(s): {', '.join(unknown)}.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        serializer = LeadCreateSerializer(data=body, context={"request": request, "view": self})
        if not serializer.is_valid():
            return _error("Some fields are not valid.", "invalid_request", status.HTTP_400_BAD_REQUEST, fields=serializer.errors)
        effective = effective_permissions(request, request.tenant)
        created = create_lead(Actor.api(request.membership), request.company.pk, effective, NewLead(**serializer.validated_data))
        lead = _detail(Lead.objects.filter(pk=created.lead.pk)).get()
        http = status.HTTP_200_OK if created.added_property is not None else status.HTTP_201_CREATED
        return Response(LeadDetailSerializer(lead).data, status=http)


class LeadDetailView(_LeadView):
    permission_required = {"get": "leads.view"}

    @extend_schema(responses={200: LeadDetailSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id):
        """One lead you may see."""
        lead = scope.get_visible_lead(
            request.company.pk, request.membership.pk, self.lead_scope(request), lead_id, prepare=_detail,
        )
        return Response(LeadDetailSerializer(lead).data)
