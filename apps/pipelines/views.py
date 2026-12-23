"""
Stage L1a: boards and their stages, read only, under /api/v1/companies/{company_id}/.

  GET boards/             the boards you may see (Sales with pipeline_sales.view, Operations with
                          pipeline_operations.view), each with its stages in order
  GET boards/{board_id}/  one of them; 404 ``board_not_found`` otherwise

Inactive boards and stages are included with ``is_active`` false. The usual tenant rules come first.
"""

from django.db.models import Prefetch
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response

from apps.access.drf_permissions import MEMBER_ONLY, effective_permissions
from apps.access.drf_views import CompanyAPIView
from apps.access.views import ERROR
from apps.common.drf import NoStoreMixin

from .models import Stage
from .serializers import BoardSerializer
from .services import visible_boards


def _boards(request):
    effective = effective_permissions(request, request.tenant)
    return visible_boards(request.company.pk, effective).prefetch_related(
        Prefetch("stages", queryset=Stage.objects.order_by("position", "name"))
    ).order_by("kind", "position", "name")


class BoardListView(NoStoreMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # filtered per board kind by visible_boards

    @extend_schema(responses={200: BoardSerializer(many=True), 403: ERROR})
    def get(self, request, company_id):
        """Your boards, Sales first, each with its stages in order."""
        return Response(BoardSerializer(_boards(request), many=True).data)


class BoardDetailView(NoStoreMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY

    @extend_schema(responses={200: BoardSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, board_id):
        """One board you may see, with its stages."""
        board = _boards(request).filter(pk=board_id).first()
        if board is None:
            return Response({"detail": "No such board.", "code": "board_not_found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(BoardSerializer(board).data)
