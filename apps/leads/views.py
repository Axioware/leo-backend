"""
Stages L1a, L1b-1, L1b-2 and L1b-3: lead endpoints, under /api/v1/companies/{company_id}/.

  GET  leads/             leads.view    the leads the member may see (``scope``), filtered, paginated
  POST leads/             leads.create  a new lead (``services.create_lead``), or the add-property
                                        choice of a duplicate phone
  GET  leads/{lead_id}/   leads.view    one lead with its contacts, properties, seats and tags
  PATCH leads/{lead_id}/  leads.edit    edit fields (``editing.update_lead``); expected_version
  DELETE leads/{lead_id}/?expected_version=N   leads.delete   soft delete; 204
  POST leads/{lead_id}/move/       leads.edit   stage move (``editing.move_lead``, move gates)
  POST leads/{lead_id}/archive/    leads.edit   archive (no-op if archived)
  POST leads/{lead_id}/unarchive/  leads.edit   unarchive (no-op if not archived)
  GET  leads/{lead_id}/activity/   leads.view   events and stage history, newest first, paginated
  PUT  leads/{lead_id}/seats/{role}/                     Admin   assign / replace a seat (L1b-2)
  DELETE leads/{lead_id}/seats/{role}/?expected_version=N  Admin   clear a seat (L1b-2)
  GET  leads/{lead_id}/notes/              leads.view   notes not deleted, pinned first, newest first (L1b-3)
  POST leads/{lead_id}/notes/              leads.edit   add a note; 201
  PATCH leads/{lead_id}/notes/{note_id}/   leads.edit   body (author or Admin) and / or pinned
  DELETE leads/{lead_id}/notes/{note_id}/  leads.edit + author or Admin   soft delete; 204
  PUT  leads/{lead_id}/tags/{tag_id}/      leads.edit   put a tag on the lead (already on it: no-op)
  DELETE leads/{lead_id}/tags/{tag_id}/    leads.edit   take a tag off the lead (not on it: no-op)
  GET  tags/                               any member   the company's tags with usage_count
  POST tags/                               settings.pipelines   create a tag; 201
  PATCH tags/{tag_id}/                     settings.pipelines   rename / recolour
  GET  leads/{lead_id}/contacts/                    leads.view   the people on the deal (L1b-4a.1)
  POST leads/{lead_id}/contacts/                    leads.edit   put an existing or new person on it; 201
  PATCH leads/{lead_id}/contacts/{link_id}/         leads.edit   role, side, label, make primary
  DELETE leads/{lead_id}/contacts/{link_id}/?expected_version=N   leads.edit   take off (not the primary)
  PATCH leads/{lead_id}/contacts/{link_id}/person/  leads.edit   edit the shared person (expected_contact_version)
  PATCH leads/{lead_id}/acquisitions/               leads.edit   the Acquisitions Save (D2.3b-1)
  PATCH leads/{lead_id}/deals/{deal_id}/            leads.edit   edit the current Deal (D2.3b-1)
  GET  leads/{lead_id}/deals/{deal_id}/expenses/    leads.view   a Deal's expenses, total and Profit (D2.3b-2)
  POST leads/{lead_id}/deals/{deal_id}/expenses/    leads.edit   add an expense to the current Deal; 201 lead detail
  PATCH leads/{lead_id}/deals/{deal_id}/expenses/{expense_id}/   leads.edit   edit (expected_version)
  DELETE leads/{lead_id}/deals/{deal_id}/expenses/{expense_id}/?expected_version=N   leads.edit   delete

Visibility comes from ``scope`` only: an out-of-scope, deleted or other company's lead is 404
``lead_not_found``, and list filters and search run inside the visible set, so they cannot reveal
anything outside it. The usual tenant rules come first (non-members 404, suspended company 403).

List query parameters (all optional; a malformed value is 400 ``invalid_filter``):
  q            text: contact name, organisation, phone or email, street address; a number = lead number
  board, stage, vendor   ids
  temperature  hot | warm | cold | none
  tag          a tag id; repeat it (?tag=a&tag=b, at most 20) for leads carrying ANY of them (L1b-3)
  archived     false (default: not archived) | true (archived only) | all
  page         page number (25 per page)

JSON bodies only. Errors are ``{"detail", "code"}`` (validation errors add ``fields``), with
``Cache-Control: no-store``:
  400 invalid_request, unknown_field, invalid_filter, intake_stage_missing, vendor_inactive,
      seat_holder_not_found, seat_holder_read_only, invalid_seat_role, not_a_duplicate, address_required,
      lead_would_be_inaccessible (the creator could not see the new lead; nothing was created),
      source_inactive, source_vendor_mismatch, stage_not_on_board, stage_inactive (L1b-1),
      invalid_role, invalid_side, side_not_allowed, invalid_label, invalid_kind, name_required,
      cannot_unset_primary (L1b-4a.1), expense_invalid (D2.3b-2)
  403 not_authorized, not_note_author (and the standard permission failure)
  404 lead_not_found, board_not_found, stage_not_found, note_not_found, tag_not_found,
      contact_link_not_found, contact_not_found (L1b-4a.1), deal_not_found (D2.3b-1), expense_not_found (D2.3b-2)
  409 tag_name_taken, contact_already_on_lead, primary_contact_locked (L1b-4a.1)
  409 contact_version_conflict, with ``current_version`` (the person's)
  409 duplicate_phone, with ``duplicates``: the matching leads the member may see (possibly none)
  409 version_conflict, with ``current_version``
  409 deal_version_conflict / expense_version_conflict, with ``current_version`` (the Deal's / the expense's);
      no_deal, deal_not_current (D2.3b-1, D2.3b-2)
  409 pre_operation_hold_off, move_form_unavailable, with ``gate`` {key, requires} (``gates``)

Gated move submissions (D2.2c-2 Phase 2; ``editing.move_lead``, ``move_gates``): the move body may
carry ``form`` (and ``request_id``, only with a form).
  400 reason_not_allowed (top-level reason with a form), unknown_field (an unknown form key),
      move_form_invalid with ``fields`` {"<field>": [{"code"}]}, invalid_request (request_id without form)
  403 company_suspended (suspended while the move waited for the company lock)
  409 move_form_required (a supported gate without its form), gate_mismatch (a form for another gate,
      or for a move without one: ``gate`` null), both with ``gate`` {key, supported, requires}
  409 request_id_conflict (the request id was used for another lead, actor or payload)
  200 with ``Idempotent-Replay: true``: the same submission again; nothing was written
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
from apps.access.drf_permissions import MEMBER_ONLY, effective_permissions
from apps.access.drf_views import CompanyAPIView
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.views import ERROR
from apps.common.drf import NoStoreMixin
from apps.contacts.models import ContactPoint
from apps.contacts.phones import normalize_phone
from apps.deals.models import Deal

from . import contacts, deal_editing, deal_expenses, editing, notes, scope, tags, timeline
from .gates import MoveBlocked
from .move_gates import MoveFormInvalid
from .models import Lead, LeadContact, LeadNote, LeadProperty, LeadTag
from .serializers import (
    AcquisitionsUpdateSerializer,
    ActivityItemSerializer,
    ContactLinkCreateSerializer,
    ContactLinkUpdateSerializer,
    ContactSerializer,
    ContactVersionConflictSerializer,
    DealEditInvalidSerializer,
    DealUpdateSerializer,
    DealVersionConflictSerializer,
    ExpenseCreateSerializer,
    ExpenseListSerializer,
    ExpenseUpdateSerializer,
    DuplicatePhoneSerializer,
    ExpectedVersionSerializer,
    LeadCardSerializer,
    LeadContactsSerializer,
    LeadCreateSerializer,
    LeadDetailSerializer,
    LeadMoveSerializer,
    LeadUpdateSerializer,
    MoveBlockedSerializer,
    MoveFormInvalidSerializer,
    NoteSerializer,
    NoteWriteSerializer,
    PersonUpdateSerializer,
    SeatAssignSerializer,
    TagSerializer,
    TagWriteSerializer,
    VersionConflictSerializer,
)
from .services import DuplicatePhone, NewLead, create_lead

NOT_FOUND_CODES = {
    "lead_not_found", "board_not_found", "stage_not_found", "note_not_found", "tag_not_found",
    "contact_link_not_found", "contact_not_found",
    "deal_not_found",  # D2.3b-1
    "expense_not_found",  # D2.3b-2
}
CONFLICT_CODES = {
    "tag_name_taken", "contact_already_on_lead", "primary_contact_locked", "request_id_conflict",
    # D2.2c-3 H3: the hand-off's state refusals.
    "deal_already_open", "recontract_not_supported", "seat_already_held",
    # D2.3b-1: deal editing
    "no_deal", "deal_not_current",
}
REPLAY_HEADER = "Idempotent-Replay"
MAX_TAG_FILTER = 20
CREATE_FIELDS = set(LeadCreateSerializer().fields)
UPDATE_FIELDS = set(LeadUpdateSerializer().fields)
MOVE_FIELDS = set(LeadMoveSerializer().fields)
DEAL_UPDATE_FIELDS = set(DealUpdateSerializer().fields)  # D2.3b-1
ACQUISITIONS_FIELDS = set(AcquisitionsUpdateSerializer().fields)
EXPENSE_CREATE_FIELDS = set(ExpenseCreateSerializer().fields)  # D2.3b-2
EXPENSE_UPDATE_FIELDS = set(ExpenseUpdateSerializer().fields)


def _error(detail, code, http, **extra):
    return Response({"detail": detail, "code": code, **extra}, status=http)


class _LeadErrorsMixin:
    def handle_exception(self, exc):
        if isinstance(exc, DuplicatePhone):
            cards = LeadCardSerializer(_cards(Lead.objects.filter(pk__in=exc.duplicates)).order_by("number"), many=True).data
            return _error(exc.messages[0], exc.code, status.HTTP_409_CONFLICT, duplicates=cards)
        if isinstance(exc, (editing.VersionConflict, contacts.ContactVersionConflict, deal_editing.DealVersionConflict,
                            deal_expenses.ExpenseVersionConflict)):
            return _error(exc.messages[0], exc.code, status.HTTP_409_CONFLICT, current_version=exc.current)
        if isinstance(exc, MoveBlocked):
            gate = None
            if exc.gate is not None:
                gate = {"key": exc.gate.key, "requires": list(exc.gate.requires)}
                if exc.show_supported:
                    gate = {"key": exc.gate.key, "supported": exc.gate.supported, "requires": list(exc.gate.requires)}
            extra = {}
            if exc.stage is not None:
                extra["stage"] = {
                    "id": str(exc.stage.pk), "board": str(exc.stage.board_id), "key": exc.stage.key,
                    "name": exc.stage.name, "manual_move": exc.stage.manual_move,
                }
            return _error(exc.messages[0], exc.code, status.HTTP_409_CONFLICT, gate=gate, **extra)
        if isinstance(exc, deal_editing.DealEditInvalid):
            return _error(exc.messages[0], exc.code, status.HTTP_400_BAD_REQUEST, fields=exc.fields)
        if isinstance(exc, MoveFormInvalid):
            return _error(exc.messages[0], exc.code, status.HTTP_400_BAD_REQUEST, fields=exc.fields)
        if isinstance(exc, editing.SeatAlreadyHeld):
            return _error(exc.messages[0], exc.code, status.HTTP_409_CONFLICT, fields=exc.fields)
        if isinstance(exc, AccessDenied):
            return _error(exc.message, exc.code, status.HTTP_403_FORBIDDEN)
        if isinstance(exc, AccessValidationError):
            http = (
                status.HTTP_404_NOT_FOUND if exc.code in NOT_FOUND_CODES
                else status.HTTP_409_CONFLICT if exc.code in CONFLICT_CODES
                else status.HTTP_400_BAD_REQUEST
            )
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
        # current_deal (D2.2c-3 H1; D2.3b-1: the latest Deal whatever its status): one query for the
        # lead's Deals with their types (no N+1); the serializer picks the current one.
        # D2.3b-2: and one query for their expenses (the Deal's expenses, total and Profit).
        Prefetch("deals", queryset=Deal.objects.select_related("deal_type").prefetch_related("expenses"),
                 to_attr="deal_list"),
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
    tag_ids = [raw for raw in params.getlist("tag") if raw != ""]
    if tag_ids:
        if len(tag_ids) > MAX_TAG_FILTER:
            raise AccessValidationError("invalid_filter", f"At most {MAX_TAG_FILTER} tag filters.")
        try:
            wanted = {uuid.UUID(raw) for raw in tag_ids}
        except ValueError:
            raise AccessValidationError("invalid_filter", "tag must be an id.") from None
        # ANY of the tags. The lead set is already the member's visible set; a tag id of another
        # company simply matches nothing.
        leads = leads.filter(Exists(LeadTag.objects.filter(lead_id=OuterRef("pk"), tag_id__in=wanted)))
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
] + [OpenApiParameter("tag", OpenApiTypes.UUID, required=False, many=True)]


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


def _body(request, allowed):
    """The JSON object body, or an error Response (not an object, unknown fields)."""
    body = request.data
    if not isinstance(body, dict):
        return None, _error("Send a JSON object.", "invalid_request", status.HTTP_400_BAD_REQUEST)
    unknown = sorted(set(body) - allowed)
    if unknown:
        return None, _error(f"Unknown field(s): {', '.join(unknown)}.", "unknown_field", status.HTTP_400_BAD_REQUEST)
    return body, None


def _valid(serializer):
    if serializer.is_valid():
        return None
    return _error("Some fields are not valid.", "invalid_request", status.HTTP_400_BAD_REQUEST, fields=serializer.errors)


def _detail_response(lead_id):
    return Response(LeadDetailSerializer(_detail(Lead.objects.filter(pk=lead_id)).get()).data)


MUTATION_ERRORS = {400: ERROR, 403: ERROR, 404: ERROR, 409: VersionConflictSerializer}


class LeadDetailView(_LeadView):
    permission_required = {"get": "leads.view", "patch": "leads.edit", "delete": "leads.delete"}

    @extend_schema(responses={200: LeadDetailSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id):
        """One lead you may see."""
        lead = scope.get_visible_lead(
            request.company.pk, request.membership.pk, self.lead_scope(request), lead_id, prepare=_detail,
        )
        return Response(LeadDetailSerializer(lead).data)

    @extend_schema(request=LeadUpdateSerializer, responses={200: LeadDetailSerializer, **MUTATION_ERRORS})
    def patch(self, request, company_id, lead_id):
        """
        Edit temperature, the money figures, vendor and source. expected_version is required; a
        stale one is 409 version_conflict. Nothing changed: the lead is returned as it is.
        """
        body, error = _body(request, UPDATE_FIELDS)
        if error:
            return error
        serializer = LeadUpdateSerializer(data=body, context={"request": request, "view": self})
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_version")
        editing.update_lead(Actor.api(request.membership), request.company.pk,
                            effective_permissions(request, request.tenant), lead_id, version, changes)
        return _detail_response(lead_id)

    @extend_schema(
        parameters=[OpenApiParameter("expected_version", OpenApiTypes.INT, required=True)],
        responses={204: None, **MUTATION_ERRORS},
    )
    def delete(self, request, company_id, lead_id):
        """Soft-delete the lead (?expected_version=N). It then disappears from every lead endpoint."""
        serializer = ExpectedVersionSerializer(data=request.query_params)
        if error := _valid(serializer):
            return error
        editing.delete_lead(Actor.api(request.membership), request.company.pk,
                            effective_permissions(request, request.tenant), lead_id,
                            serializer.validated_data["expected_version"])
        return Response(status=status.HTTP_204_NO_CONTENT)


DEAL_EDIT_ERRORS = {
    400: DealEditInvalidSerializer, 403: ERROR, 404: ERROR,
    409: OpenApiResponse(DealVersionConflictSerializer, description=(
        "version_conflict / deal_version_conflict with current_version; no_deal, deal_not_current without it."
    )),
}


class LeadAcquisitionsView(_LeadView):
    """D2.3b-1: the Acquisitions section's one Save (``deal_editing.update_acquisitions``)."""

    permission_required = {"patch": "leads.edit"}

    @extend_schema(request=AcquisitionsUpdateSerializer, responses={200: LeadDetailSerializer, **DEAL_EDIT_ERRORS})
    def patch(self, request, company_id, lead_id):
        """
        Save the Acquisitions section: the lead's figures and Offer % and the current Deal's price, fee, type
        and Under contract date, together or not at all. expected_version is the lead's; deal_expected_version
        (the Deal's) is required with any Deal field. Stale either: 409, nothing saved. Errors:
        400 invalid_request, unknown_field, deal_expected_version_required, deal_edit_invalid (fields);
        403 not_authorized, company_suspended; 404 lead_not_found; 409 version_conflict, deal_version_conflict,
        no_deal.
        """
        body, error = _body(request, ACQUISITIONS_FIELDS)
        if error:
            return error
        serializer = AcquisitionsUpdateSerializer(data=body)
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_version")
        deal_version = changes.pop("deal_expected_version", None)
        deal_editing.update_acquisitions(Actor.api(request.membership), request.company.pk,
                                         effective_permissions(request, request.tenant), lead_id, version,
                                         deal_version, changes)
        return _detail_response(lead_id)


class LeadDealView(_LeadView):
    """D2.3b-1: edit the lead's current Deal (``deal_editing.update_deal``)."""

    permission_required = {"patch": "leads.edit"}

    @extend_schema(request=DealUpdateSerializer, responses={200: LeadDetailSerializer, **DEAL_EDIT_ERRORS})
    def patch(self, request, company_id, lead_id, deal_id):
        """
        Edit the current Deal's buyer price, revenue, deal type or Under contract date (the deal type may change
        on open, cancelled and closed deals). expected_version is the Deal's. Errors: 400 invalid_request,
        unknown_field, deal_edit_invalid (fields); 403 not_authorized, company_suspended; 404 lead_not_found,
        deal_not_found; 409 deal_version_conflict, deal_not_current.
        """
        body, error = _body(request, DEAL_UPDATE_FIELDS)
        if error:
            return error
        serializer = DealUpdateSerializer(data=body)
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_version")
        deal_editing.update_deal(Actor.api(request.membership), request.company.pk,
                                 effective_permissions(request, request.tenant), lead_id, deal_id, version, changes)
        return _detail_response(lead_id)


# --- D2.3b-2: deal expenses -----------------------------------------------------------------

EXPENSE_ERRORS = {
    400: ERROR, 403: ERROR, 404: ERROR,
    409: OpenApiResponse(DealVersionConflictSerializer, description=(
        "expense_version_conflict with current_version (the expense's); deal_not_current without it."
    )),
}


class LeadDealExpensesView(_LeadView):
    """D2.3b-2: a Deal's expenses (``deal_expenses``)."""

    permission_required = {"get": "leads.view", "post": "leads.edit"}

    @extend_schema(responses={200: ExpenseListSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id, deal_id):
        """
        Any of the lead's Deals (open, cancelled or closed): its expenses in the order added, their total and
        the calculated Profit (revenue minus the total; null without a revenue). 404 lead_not_found,
        deal_not_found.
        """
        lead = scope.get_visible_lead(request.company.pk, request.membership.pk, self.lead_scope(request), lead_id)
        deal = Deal.objects.filter(company_id=request.company.pk, lead_id=lead.pk, pk=deal_id).first()
        if deal is None:
            return _error("No such deal on this lead.", "deal_not_found", status.HTTP_404_NOT_FOUND)
        return Response(ExpenseListSerializer(deal).data)

    @extend_schema(request=ExpenseCreateSerializer, responses={201: LeadDetailSerializer, **EXPENSE_ERRORS})
    def post(self, request, company_id, lead_id, deal_id):
        """
        Add an expense to the lead's current Deal (open, cancelled or closed). category defaults to rehab; amount
        is required (0 or more); note is optional. Returns the lead detail (the Deal's expenses, total and
        Profit). Errors: 400 invalid_request, unknown_field; 403 not_authorized, company_suspended;
        404 lead_not_found, deal_not_found; 409 deal_not_current.
        """
        body, error = _body(request, EXPENSE_CREATE_FIELDS)
        if error:
            return error
        serializer = ExpenseCreateSerializer(data=body)
        if error := _valid(serializer):
            return error
        deal_expenses.add_expense(Actor.api(request.membership), request.company.pk,
                                  effective_permissions(request, request.tenant), lead_id, deal_id,
                                  dict(serializer.validated_data))
        response = _detail_response(lead_id)
        response.status_code = status.HTTP_201_CREATED
        return response


class LeadDealExpenseView(_LeadView):
    """D2.3b-2: edit or delete one expense of the lead's current Deal."""

    permission_required = {"patch": "leads.edit", "delete": "leads.edit"}

    @extend_schema(request=ExpenseUpdateSerializer, responses={200: LeadDetailSerializer, **EXPENSE_ERRORS})
    def patch(self, request, company_id, lead_id, deal_id, expense_id):
        """
        Change the category, amount and / or note. expected_version is the expense's. Returns the lead detail.
        Errors: 400 invalid_request, unknown_field; 403 not_authorized, company_suspended; 404 lead_not_found,
        deal_not_found, expense_not_found; 409 expense_version_conflict, deal_not_current.
        """
        body, error = _body(request, EXPENSE_UPDATE_FIELDS)
        if error:
            return error
        serializer = ExpenseUpdateSerializer(data=body)
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_version")
        deal_expenses.update_expense(Actor.api(request.membership), request.company.pk,
                                     effective_permissions(request, request.tenant), lead_id, deal_id, expense_id,
                                     version, changes)
        return _detail_response(lead_id)

    @extend_schema(
        parameters=[OpenApiParameter("expected_version", OpenApiTypes.INT, required=True)],
        responses={200: LeadDetailSerializer, **EXPENSE_ERRORS},
    )
    def delete(self, request, company_id, lead_id, deal_id, expense_id):
        """
        Delete an expense (?expected_version=N, the expense's). Returns the lead detail, so the total and Profit
        are current. Errors as for PATCH.
        """
        serializer = ExpectedVersionSerializer(data=request.query_params)
        if error := _valid(serializer):
            return error
        deal_expenses.delete_expense(Actor.api(request.membership), request.company.pk,
                                     effective_permissions(request, request.tenant), lead_id, deal_id, expense_id,
                                     serializer.validated_data["expected_version"])
        return _detail_response(lead_id)


class LeadMoveView(_LeadView):
    permission_required = {"post": "leads.edit"}

    @extend_schema(
        request=LeadMoveSerializer,
        parameters=[
            OpenApiParameter(
                REPLAY_HEADER, OpenApiTypes.STR, location=OpenApiParameter.HEADER, response=[200],
                description='"true" when the response answers an earlier identical submission (same request_id); '
                "nothing was written.",
            ),
        ],
        responses={
            200: LeadDetailSerializer,
            400: OpenApiResponse(MoveFormInvalidSerializer, description="move_form_invalid (with fields), or another 400 code"),
            403: ERROR, 404: ERROR,
            409: OpenApiResponse(
                MoveBlockedSerializer,
                description="version_conflict, request_id_conflict, a refused move gate (move_form_unavailable, "
                "pre_operation_hold_off), move_form_required, gate_mismatch, stage_automation_only "
                "(an automation-only destination, with stage), or a refused Under Contract hand-off "
                "(deal_already_open, recontract_not_supported, seat_already_held with fields)",
            ),
        },
    )
    def post(self, request, company_id, lead_id):
        """
        Move the lead to a stage (on the same or another board). Moving to its own stage changes nothing.
        A move into Cold, Dead or Cancelled, and a Sales lead's move into the Under Contract board (the
        hand-off: opens the Deal and fills Dispo / TC), needs its form (``form``); see GET move-forms/.
        A move into Cancelled cancels the lead's open Deal and keeps its seats.
        """
        body, error = _body(request, MOVE_FIELDS)
        if error:
            return error
        serializer = LeadMoveSerializer(data=body)
        if error := _valid(serializer):
            return error
        data = serializer.validated_data
        result = editing.move_lead(
            Actor.api(request.membership), request.company.pk, effective_permissions(request, request.tenant), lead_id,
            data["expected_version"], data["board"], data["stage"], data["reason"],
            form=data.get("form"), request_id=data.get("request_id"),
        )
        response = _detail_response(lead_id)
        if result.replayed:
            response[REPLAY_HEADER] = "true"
        return response


class _ArchiveView(_LeadView):
    permission_required = {"post": "leads.edit"}
    service = None

    def post(self, request, company_id, lead_id):
        body, error = _body(request, {"expected_version"})
        if error:
            return error
        serializer = ExpectedVersionSerializer(data=body)
        if error := _valid(serializer):
            return error
        type(self).service(Actor.api(request.membership), request.company.pk,
                          effective_permissions(request, request.tenant), lead_id,
                          serializer.validated_data["expected_version"])
        return _detail_response(lead_id)


class LeadArchiveView(_ArchiveView):
    service = staticmethod(editing.archive_lead)

    @extend_schema(request=ExpectedVersionSerializer, responses={200: LeadDetailSerializer, **MUTATION_ERRORS})
    def post(self, request, company_id, lead_id):
        """Archive the lead (already archived: no change). Archived leads leave the default list."""
        return super().post(request, company_id, lead_id)


class LeadUnarchiveView(_ArchiveView):
    service = staticmethod(editing.unarchive_lead)

    @extend_schema(request=ExpectedVersionSerializer, responses={200: LeadDetailSerializer, **MUTATION_ERRORS})
    def post(self, request, company_id, lead_id):
        """Unarchive the lead (not archived: no change)."""
        return super().post(request, company_id, lead_id)


class LeadActivityView(_LeadView):
    permission_required = {"get": "leads.view"}

    @extend_schema(responses={200: ActivityItemSerializer(many=True), 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id):
        """The lead's activity (events and stage history), newest first, 25 per page."""
        lead = scope.get_visible_lead(request.company.pk, request.membership.pk, self.lead_scope(request), lead_id)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(timeline.activity(lead), request, view=self)
        return paginator.get_paginated_response(timeline.render(page))


SEAT_FIELDS = set(SeatAssignSerializer().fields)


class LeadSeatView(_LeadView):
    """
    L1b-2. Any member reaches the service, which applies the seat policy (``seats.authorize``:
    Admins only, for now) AFTER resolving the lead's visibility and BEFORE comparing versions, so a
    refused actor never sees the current version.
    """

    permission_required = MEMBER_ONLY

    @extend_schema(request=SeatAssignSerializer, responses={200: LeadDetailSerializer, **MUTATION_ERRORS})
    def put(self, request, company_id, lead_id, role):
        """Assign or replace the holder of a seat (sales, operations, tc, underwriter, manager)."""
        body, error = _body(request, SEAT_FIELDS)
        if error:
            return error
        serializer = SeatAssignSerializer(data=body)
        if error := _valid(serializer):
            return error
        data = serializer.validated_data
        editing.assign_seat(Actor.api(request.membership), request.company.pk,
                            effective_permissions(request, request.tenant), lead_id,
                            data["expected_version"], role, data["membership"])
        return _detail_response(lead_id)

    @extend_schema(
        parameters=[OpenApiParameter("expected_version", OpenApiTypes.INT, required=True)],
        responses={200: LeadDetailSerializer, **MUTATION_ERRORS},
    )
    def delete(self, request, company_id, lead_id, role):
        """Clear a seat (?expected_version=N). An empty seat: no change."""
        serializer = ExpectedVersionSerializer(data=request.query_params)
        if error := _valid(serializer):
            return error
        editing.clear_seat(Actor.api(request.membership), request.company.pk,
                           effective_permissions(request, request.tenant), lead_id,
                           serializer.validated_data["expected_version"], role)
        return _detail_response(lead_id)


# --- L1b-3 notes ----------------------------------------------------------------------------

NOTE_FIELDS = set(NoteWriteSerializer().fields)


class LeadNoteListView(_LeadView):
    permission_required = {"get": "leads.view", "post": "leads.edit"}

    @extend_schema(responses={200: NoteSerializer(many=True), 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id):
        """The lead's notes (not deleted), pinned first, then newest first, 25 per page."""
        found = notes.visible_notes(request.company.pk, request.membership.pk, self.lead_scope(request), lead_id)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(found, request, view=self)
        return paginator.get_paginated_response(NoteSerializer(page, many=True).data)

    @extend_schema(request=NoteWriteSerializer, responses={201: NoteSerializer, 400: ERROR, 403: ERROR, 404: ERROR})
    def post(self, request, company_id, lead_id):
        """Add a team note (1 to 10,000 characters; may be sent pinned)."""
        body, error = _body(request, NOTE_FIELDS)
        if error:
            return error
        serializer = NoteWriteSerializer(data=body)
        if error := _valid(serializer):
            return error
        data = serializer.validated_data
        note = notes.add_note(Actor.api(request.membership), request.company.pk,
                              effective_permissions(request, request.tenant), lead_id, data["body"],
                              data.get("pinned", False))
        return Response(NoteSerializer(_note(note.pk)).data, status=status.HTTP_201_CREATED)


def _note(note_id):
    return LeadNote.objects.select_related("author__user").get(pk=note_id)


class LeadNoteDetailView(_LeadView):
    permission_required = {"patch": "leads.edit", "delete": "leads.edit"}

    @extend_schema(request=NoteWriteSerializer, responses={200: NoteSerializer, 400: ERROR, 403: ERROR, 404: ERROR})
    def patch(self, request, company_id, lead_id, note_id):
        """
        Change the text (the author or an Admin) and / or pin / unpin (anyone who can edit the lead).
        Notes have no version: the last change wins. Unchanged values change nothing.
        """
        body, error = _body(request, NOTE_FIELDS)
        if error:
            return error
        if not body:
            return _error("Send body and / or pinned.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        serializer = NoteWriteSerializer(data=body, partial=True)
        if error := _valid(serializer):
            return error
        note = notes.update_note(Actor.api(request.membership), request.company.pk,
                                 effective_permissions(request, request.tenant), lead_id, note_id,
                                 dict(serializer.validated_data))
        return Response(NoteSerializer(_note(note.pk)).data)

    @extend_schema(responses={204: None, 403: ERROR, 404: ERROR})
    def delete(self, request, company_id, lead_id, note_id):
        """Delete a note (the author or an Admin). It leaves the note list and the timeline."""
        notes.delete_note(Actor.api(request.membership), request.company.pk,
                          effective_permissions(request, request.tenant), lead_id, note_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- L1b-3 tags -----------------------------------------------------------------------------

TAG_FIELDS = set(TagWriteSerializer().fields)


class LeadTagView(_LeadView):
    permission_required = {"put": "leads.edit", "delete": "leads.edit"}

    @extend_schema(request=None, responses={200: LeadDetailSerializer, 403: ERROR, 404: ERROR})
    def put(self, request, company_id, lead_id, tag_id):
        """Put one of the company's tags on the lead. Already on it: no change."""
        tags.add_tag(Actor.api(request.membership), request.company.pk,
                     effective_permissions(request, request.tenant), lead_id, tag_id)
        return _detail_response(lead_id)

    @extend_schema(responses={200: LeadDetailSerializer, 403: ERROR, 404: ERROR})
    def delete(self, request, company_id, lead_id, tag_id):
        """Take a tag off the lead. Not on it: no change."""
        tags.remove_tag(Actor.api(request.membership), request.company.pk,
                        effective_permissions(request, request.tenant), lead_id, tag_id)
        return _detail_response(lead_id)


class _TagView(_LeadView):
    def tag_response(self, request, tag_id, http=status.HTTP_200_OK):
        tag = tags.company_tags(request.company.pk, request.membership.pk, self.lead_scope(request)).get(pk=tag_id)
        return Response(TagSerializer(tag).data, status=http)


class TagListView(_TagView):
    permission_required = {"get": MEMBER_ONLY, "post": "settings.pipelines"}

    @extend_schema(responses={200: TagSerializer(many=True), 403: ERROR})
    def get(self, request, company_id):
        """
        The company's lead tags by name (not paginated), each with usage_count: the leads YOU may
        see that carry it (deleted leads excluded, archived included).
        """
        found = tags.company_tags(request.company.pk, request.membership.pk, self.lead_scope(request))
        return Response(TagSerializer(found, many=True).data)

    @extend_schema(request=TagWriteSerializer, responses={201: TagSerializer, 400: ERROR, 403: ERROR, 409: ERROR})
    def post(self, request, company_id):
        """Create a tag (Settings: Pipelines). Names are unique ignoring case; color is #rrggbb or empty."""
        body, error = _body(request, TAG_FIELDS)
        if error:
            return error
        serializer = TagWriteSerializer(data=body)
        if error := _valid(serializer):
            return error
        data = serializer.validated_data
        tag = tags.create_tag(Actor.api(request.membership), request.company.pk,
                              effective_permissions(request, request.tenant), data["name"], data.get("color", ""))
        return self.tag_response(request, tag.pk, status.HTTP_201_CREATED)


class TagDetailView(_TagView):
    permission_required = {"patch": "settings.pipelines"}

    @extend_schema(request=TagWriteSerializer, responses={200: TagSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ERROR})
    def patch(self, request, company_id, tag_id):
        """Rename and / or recolour a tag (Settings: Pipelines)."""
        body, error = _body(request, TAG_FIELDS)
        if error:
            return error
        if not body:
            return _error("Send name and / or color.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        serializer = TagWriteSerializer(data=body, partial=True)
        if error := _valid(serializer):
            return error
        tag = tags.update_tag(Actor.api(request.membership), request.company.pk,
                              effective_permissions(request, request.tenant), tag_id, dict(serializer.validated_data))
        return self.tag_response(request, tag.pk)


# --- L1b-4a.1 contacts on a deal ------------------------------------------------------------

LINK_CREATE_FIELDS = set(ContactLinkCreateSerializer().fields)
LINK_UPDATE_FIELDS = set(ContactLinkUpdateSerializer().fields)
PERSON_CREATE_FIELDS = {"first_name", "last_name", "company_name", "notes", "kind"}
PERSON_UPDATE_FIELDS = set(PersonUpdateSerializer().fields)
CONTACT_ERRORS = {400: ERROR, 403: ERROR, 404: ERROR, 409: VersionConflictSerializer}


def _contacts_response(lead_id, http=status.HTTP_200_OK):
    lead = Lead.objects.get(pk=lead_id)
    data = {"lead_version": lead.version, "contacts": contacts.links_of(lead)}
    return Response(LeadContactsSerializer(data).data, status=http)


class LeadContactListView(_LeadView):
    permission_required = {"get": "leads.view", "post": "leads.edit"}

    @extend_schema(responses={200: LeadContactsSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, lead_id):
        """The people on this deal, primary first, with the lead's version."""
        lead, links = contacts.visible_lead_contacts(
            request.company.pk, request.membership.pk, self.lead_scope(request), lead_id,
        )
        return Response(LeadContactsSerializer({"lead_version": lead.version, "contacts": links}).data)

    @extend_schema(request=ContactLinkCreateSerializer, responses={201: LeadContactsSerializer, **CONTACT_ERRORS})
    def post(self, request, company_id, lead_id):
        """
        Put a person on the deal: ``contact`` (an existing person of the company) or ``person`` (a new
        one; a first or last name is required). A seller added to a deal with no primary becomes primary.
        """
        body, error = _body(request, LINK_CREATE_FIELDS)
        if error:
            return error
        person = body.get("person")
        if isinstance(person, dict):
            unknown = sorted(set(person) - PERSON_CREATE_FIELDS)
            if unknown:
                return _error(f"Unknown field(s): {', '.join(f'person.{u}' for u in unknown)}.", "unknown_field",
                              status.HTTP_400_BAD_REQUEST)
        serializer = ContactLinkCreateSerializer(data=body)
        if error := _valid(serializer):
            return error
        data = serializer.validated_data
        result = contacts.add_contact(
            Actor.api(request.membership), request.company.pk, effective_permissions(request, request.tenant),
            lead_id, data["expected_version"], role=data["role"], side=data.get("side", ""),
            label=data.get("label", ""), contact_id=data.get("contact"),
            person=dict(data["person"]) if "person" in data else None,
        )
        return _contacts_response(result.lead.pk, status.HTTP_201_CREATED)


class LeadContactDetailView(_LeadView):
    permission_required = {"patch": "leads.edit", "delete": "leads.edit"}

    @extend_schema(request=ContactLinkUpdateSerializer, responses={200: LeadContactsSerializer, **CONTACT_ERRORS})
    def patch(self, request, company_id, lead_id, link_id):
        """
        Change this person's role, side or label on this deal, or make them the primary contact
        (``is_primary: true``; the previous primary keeps their role). Unchanged values change nothing.
        """
        body, error = _body(request, LINK_UPDATE_FIELDS)
        if error:
            return error
        serializer = ContactLinkUpdateSerializer(data=body)
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_version")
        if not changes:
            return _error("Send role, side, label and / or is_primary.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        result = contacts.update_link(Actor.api(request.membership), request.company.pk,
                                      effective_permissions(request, request.tenant), lead_id, link_id, version, changes)
        return _contacts_response(result.lead.pk)

    @extend_schema(
        parameters=[OpenApiParameter("expected_version", OpenApiTypes.INT, required=True)],
        responses={200: LeadContactsSerializer, **CONTACT_ERRORS},
    )
    def delete(self, request, company_id, lead_id, link_id):
        """Take the person off this deal (?expected_version=N). The person is kept. Not the primary."""
        serializer = ExpectedVersionSerializer(data=request.query_params)
        if error := _valid(serializer):
            return error
        lead = contacts.remove_link(Actor.api(request.membership), request.company.pk,
                                    effective_permissions(request, request.tenant), lead_id, link_id,
                                    serializer.validated_data["expected_version"])
        return _contacts_response(lead.pk)


class LeadContactPersonView(_LeadView):
    permission_required = {"patch": "leads.edit"}

    @extend_schema(
        request=PersonUpdateSerializer,
        responses={200: ContactSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ContactVersionConflictSerializer},
    )
    def patch(self, request, company_id, lead_id, link_id):
        """
        Edit the shared person (names, organisation, notes, kind) through this deal. The change shows
        on every deal the person is on; only the person's version changes, never a lead's.
        """
        body, error = _body(request, PERSON_UPDATE_FIELDS)
        if error:
            return error
        serializer = PersonUpdateSerializer(data=body)
        if error := _valid(serializer):
            return error
        changes = dict(serializer.validated_data)
        version = changes.pop("expected_contact_version")
        if not changes:
            return _error("Send at least one person field.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        result = contacts.update_person(Actor.api(request.membership), request.company.pk,
                                        effective_permissions(request, request.tenant), lead_id, link_id, version, changes)
        person = type(result.contact).objects.prefetch_related("points").get(pk=result.contact.pk)
        return Response(ContactSerializer(person).data)
