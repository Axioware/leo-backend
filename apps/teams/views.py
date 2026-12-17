"""
Teams API, under /api/v1/companies/{company_id}/teams/.

Every method needs ``team.teams``. The company comes from the URL; a team of
another company is a 404. Writes go through ``apps.teams.services``, which check
the permission again under the company lock.
"""

from django.db.models import Prefetch
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response

from apps.access.actors import Actor
from apps.access.drf_views import CompanyGenericViewSet
from apps.access.exceptions import AccessDenied, AccessValidationError

from . import services
from .models import Team
from .serializers import (
    AddMemberSerializer,
    MemberSerializer,
    TeamCreateSerializer,
    TeamRenameSerializer,
    TeamSerializer,
)

NOT_FOUND = {"team_not_found", "not_a_member", "company_not_found"}
CONFLICT = {"already_member", "last_member"}


class TeamViewSet(CompanyGenericViewSet):
    queryset = Team.objects.all()
    serializer_class = TeamSerializer
    lookup_url_kwarg = "team_id"
    permission_required = services.PERMISSION

    def get_queryset(self):
        return super().get_queryset().prefetch_related(
            Prefetch("member_links", queryset=services.team_member_links())
        )

    def handle_exception(self, exc):
        if isinstance(exc, AccessValidationError):
            code = exc.code
            http = (
                status.HTTP_404_NOT_FOUND if code in NOT_FOUND
                else status.HTTP_409_CONFLICT if code in CONFLICT
                else status.HTTP_400_BAD_REQUEST
            )
            return Response({"detail": exc.messages[0], "code": code}, status=http)
        if isinstance(exc, AccessDenied):
            return Response(
                {"detail": exc.message, "code": exc.code}, status=status.HTTP_403_FORBIDDEN
            )
        return super().handle_exception(exc)

    def _actor(self):
        return Actor.api(self.request.membership)

    def _input(self, serializer_class):
        serializer = serializer_class(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def _represent(self, team_id, http=status.HTTP_200_OK):
        team = self.get_queryset().get(pk=team_id)
        return Response(TeamSerializer(team).data, status=http)

    def _page(self, queryset, to_item=lambda row: row):
        rows = self.paginate_queryset(queryset)
        return self.get_paginated_response(
            MemberSerializer([to_item(r) for r in rows], many=True).data
        )

    def list(self, request, company_id=None):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(TeamSerializer(page, many=True).data)

    @extend_schema(request=TeamCreateSerializer, responses={201: TeamSerializer})
    def create(self, request, company_id=None):
        data = self._input(TeamCreateSerializer)
        team = services.create_team(
            self._actor(), request.company, data["name"], data["member_ids"]
        )
        return self._represent(team.pk, status.HTTP_201_CREATED)

    def retrieve(self, request, company_id=None, team_id=None):
        return Response(TeamSerializer(self.get_object()).data)

    @extend_schema(request=TeamRenameSerializer, responses=TeamSerializer)
    def partial_update(self, request, company_id=None, team_id=None):
        team = self.get_object()
        services.rename_team(self._actor(), team, self._input(TeamRenameSerializer)["name"])
        return self._represent(team.pk)

    def destroy(self, request, company_id=None, team_id=None):
        services.delete_team(self._actor(), self.get_object())
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(responses=MemberSerializer(many=True))
    def members(self, request, company_id=None, team_id=None):
        links = services.list_team_members(self._actor(), self.get_object())
        return self._page(links, lambda link: link.membership)

    @extend_schema(request=AddMemberSerializer, responses={201: TeamSerializer})
    def add_member(self, request, company_id=None, team_id=None):
        team = self.get_object()
        services.add_member(self._actor(), team, self._input(AddMemberSerializer)["membership_id"])
        return self._represent(team.pk, status.HTTP_201_CREATED)

    def remove_member(self, request, company_id=None, team_id=None, membership_id=None):
        services.remove_member(self._actor(), self.get_object(), membership_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(responses=MemberSerializer(many=True))
    def unassigned_members(self, request, company_id=None):
        return self._page(services.list_unassigned_members(self._actor(), request.company))
