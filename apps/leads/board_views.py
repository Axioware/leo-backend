"""
Stage D2.0: the Kanban board read endpoints, under /api/v1/companies/{company_id}/.

  GET boards/{board_id}/view/                       leads.view   the whole board: tabs and counts,
                                                                 every column's count and first 50
                                                                 cards, the hand-off, header total
  GET boards/{board_id}/columns/{stage_id}/cards/   leads.view   the next 50 cards of one column
  GET boards/{board_id}/columns/handoff/cards/      leads.view   the next 50 hand-off cards
  GET move-forms/                                   leads.view   D2.2c-1: every move gate, whether
                                                                 it is supported and its form
                                                                 definition (read only)

The board must be one the member may see (Sales boards ``pipeline_sales.view``, Operations boards
``pipeline_operations.view``); otherwise 404 ``board_not_found``. Cards and counts come from
``board.matching_leads`` only (the ``scope`` visibility rule, archived and deleted leads left
out). The usual tenant rules come first (non-members 404, suspended company 403).

Query parameters, strictly validated (anything else is 400 ``invalid_filter``):
  q               name, address or phone (at most 100 characters, 10 words)
  vendor, channel ids, repeatable; given together they mean channel OR vendor
  tag             id, repeatable: ANY of the tags
  temperature     hot | warm | cold | none, repeatable
  created_after   ISO 8601 with offset, inclusive
  created_before  ISO 8601 with offset, exclusive
  sort            newest (the only sort in D2.0; anything else is 400 ``invalid_sort``)
  cursor          column endpoints only: a ``next_cursor`` (400 ``invalid_cursor`` if tampered
                  with, or from another company, board, column, sort or filters)

Errors are ``{"detail", "code"}`` with ``Cache-Control: no-store``: 400 invalid_filter,
invalid_sort, invalid_cursor; 403 the standard permission failure; 404 board_not_found,
stage_not_found, column_not_found.
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.response import Response

from apps.access.drf_permissions import effective_permissions
from apps.access.exceptions import AccessValidationError
from apps.access.views import ERROR

from . import board, move_forms
from .board_serializers import BoardViewSerializer, ColumnPageSerializer
from .move_form_serializers import MoveFormsSerializer
from .views import _LeadView, _cards


def _prepare(leads):
    return _cards(leads)


FILTERS = [
    OpenApiParameter("q", OpenApiTypes.STR, required=False, description="Name, address or phone."),
    OpenApiParameter("vendor", OpenApiTypes.UUID, required=False, many=True),
    OpenApiParameter("channel", OpenApiTypes.UUID, required=False, many=True),
    OpenApiParameter("tag", OpenApiTypes.UUID, required=False, many=True),
    OpenApiParameter("temperature", OpenApiTypes.STR, required=False, many=True, enum=list(board.TEMPERATURES)),
    OpenApiParameter("created_after", OpenApiTypes.DATETIME, required=False, description="Inclusive."),
    OpenApiParameter("created_before", OpenApiTypes.DATETIME, required=False, description="Exclusive."),
    OpenApiParameter("sort", OpenApiTypes.STR, required=False, enum=list(board.SORTS)),
]
CURSOR = OpenApiParameter("cursor", OpenApiTypes.STR, required=False, description="A column's next_cursor.")
ERRORS = {400: ERROR, 403: ERROR, 404: ERROR}


class _BoardView(_LeadView):
    permission_required = {"get": "leads.view"}

    def handle_exception(self, exc):
        if isinstance(exc, AccessValidationError) and exc.code == "column_not_found":
            return Response({"detail": exc.messages[0], "code": exc.code}, status=status.HTTP_404_NOT_FOUND)
        return super().handle_exception(exc)

    def context(self, request, board_id, *, cursor_allowed):
        params = board.parse_params(request.query_params, cursor_allowed=cursor_allowed)
        effective = effective_permissions(request, request.tenant)
        return board.load_board(request.company.pk, request.membership.pk, effective, board_id, params)


class BoardOverviewView(_BoardView):
    @extend_schema(parameters=FILTERS, responses={200: BoardViewSerializer, **ERRORS})
    def get(self, request, company_id, board_id):
        """The whole board in one response: tabs, columns with counts and their first 50 cards, the hand-off."""
        ctx = self.context(request, board_id, cursor_allowed=False)
        return Response(BoardViewSerializer(board.overview(ctx, _prepare)).data)


class BoardColumnCardsView(_BoardView):
    @extend_schema(parameters=[*FILTERS, CURSOR], responses={200: ColumnPageSerializer, **ERRORS})
    def get(self, request, company_id, board_id, stage_id):
        """The next 50 cards of one column, Newest first, after ``cursor``."""
        ctx = self.context(request, board_id, cursor_allowed=True)
        return Response(ColumnPageSerializer(board.column_page(ctx, str(stage_id), _prepare)).data)


class BoardHandoffCardsView(_BoardView):
    @extend_schema(parameters=[*FILTERS, CURSOR], responses={200: ColumnPageSerializer, **ERRORS})
    def get(self, request, company_id, board_id):
        """The next 50 hand-off cards (the Operations deals shown on Sales Active Leads), after ``cursor``."""
        ctx = self.context(request, board_id, cursor_allowed=True)
        return Response(ColumnPageSerializer(board.column_page(ctx, board.HANDOFF, _prepare)).data)


class MoveFormsView(_LeadView):
    """D2.2c-1: the move-form definitions. Read only; the move endpoint stays the authority."""

    permission_required = {"get": "leads.view"}

    @extend_schema(responses={200: MoveFormsSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id):
        """
        Every move gate: ``supported`` (the move endpoint accepts it), the 409 ``refusal_code``
        while it does not, and its form definition, or null when none is published. Options are
        the company's enabled ones, in order. Requiredness ``unknown`` is unresolved LEO behaviour.
        """
        return Response(MoveFormsSerializer(move_forms.definitions(request.company.pk)).data)
