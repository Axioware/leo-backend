"""
Stage 11.4 Phase 2b and 2c: a member's availability settings, "Go unavailable" and time off.

  Phase 2b (``write_services``):
    GET   /api/v1/companies/{company_id}/members/{membership_id}/availability/
    PATCH /api/v1/companies/{company_id}/members/{membership_id}/availability/
    PUT   /api/v1/companies/{company_id}/members/{membership_id}/availability/unavailable/

  Phase 2c (``time_off``; details and extra error codes in the section comment below):
    GET   /api/v1/companies/{company_id}/members/{membership_id}/time-off/
    POST  /api/v1/companies/{company_id}/members/{membership_id}/time-off/
    PATCH /api/v1/companies/{company_id}/members/{membership_id}/time-off/{time_off_id}/
    POST  /api/v1/companies/{company_id}/members/{membership_id}/time-off/{time_off_id}/cancel/

Any active member of the company may READ any active member's settings and time off (Read Only
included). Changing either follows ``write_services`` (the approved matrix: yourself unless
Read Only; an Admin anyone; a holder of ``team.manage_availability`` anyone but an Admin). The
usual tenant rules come first: non-members and former members get 404, a suspended company 403
(for reads too, as on every company endpoint). The target must be an ACTIVE member of an ACTIVE
account of this company, else 404 ``member_not_found``.

JSON bodies only (415 otherwise, DRF's standard body). Errors are ``{"detail", "code"}`` with
``Cache-Control: no-store``:
  * 400: ``invalid_request``, ``unknown_field`` and the validation codes of ``write_services``
    (``working_hours_incomplete``, ``duplicate_weekday``, ``invalid_weekday``,
    ``invalid_working_hours``, ``times_required``, ``start_not_before_end``, ``invalid_time``,
    ``seconds_not_allowed``, ``invalid_timezone``);
  * 403: ``read_only_cannot_modify``, ``not_authorized``, ``only_admin_manages_admin``,
    ``actor_inactive``, ``company_suspended`` (a suspension that committed while the change
    waited for the lock);
  * 404: ``member_not_found``;
  * 409: ``stale_version``.
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from apps.access.actors import Actor
from apps.access.drf_permissions import MEMBER_ONLY
from apps.access.drf_views import CompanyAPIView, CompanyGenericAPIView
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.views import ERROR
from apps.common.drf import NoStoreMixin

from .models import MemberTimeOff
from .serializers import (
    AvailabilityPatchSerializer,
    AvailabilitySettingsSerializer,
    TimeOffCancelSerializer,
    TimeOffCreateSerializer,
    TimeOffEditSerializer,
    TimeOffSerializer,
    UnavailableSerializer,
    settings_payload,
    time_off_payload,
)
from .services import list_time_off
from .time_off import cancel_time_off, create_time_off, edit_time_off, member_today, parse_date
from .write_services import (
    UNSET,
    availability_member,
    set_unavailable,
    settings_of,
    update_availability_settings,
)

PATCH_FIELDS = {"expected_version", "use_own_hours", "timezone", "working_hours"}
NOT_FOUND_CODES = {"member_not_found", "time_off_not_found"}
CONFLICT_CODES = {"stale_version", "time_off_not_editable", "time_off_cancelled"}


def _error(detail, code, http):
    return Response({"detail": detail, "code": code}, status=http)


class _AvailabilityErrorsMixin:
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


def _respond(target):
    settings, version = settings_of(target)
    return Response(settings_payload(target, settings, version))


class MemberAvailabilityView(NoStoreMixin, _AvailabilityErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # reads: any active member; writes: write_services decides
    parser_classes = [JSONParser]

    @extend_schema(responses={200: AvailabilitySettingsSerializer, 403: ERROR, 404: ERROR})
    def get(self, request, company_id, membership_id):
        """A member's working hours, time zone and "Go unavailable" state, with their version."""
        target = availability_member(request.company.pk, membership_id)
        if target is None:
            raise AccessValidationError("member_not_found", "No such member.")
        return _respond(target)

    @extend_schema(
        request=AvailabilityPatchSerializer,
        responses={200: AvailabilitySettingsSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ERROR},
    )
    def patch(self, request, company_id, membership_id):
        """
        Change any of use_own_hours, timezone and working_hours (all seven days), as read at
        expected_version. Nothing else sent: a success that changes nothing.
        """
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with expected_version.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - PATCH_FIELDS:
            return _error("Only expected_version, use_own_hours, timezone and working_hours can be sent.",
                          "unknown_field", status.HTTP_400_BAD_REQUEST)
        if "expected_version" not in body:
            return _error("expected_version is required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        result = update_availability_settings(
            Actor.api(request.membership), request.company.pk, membership_id,
            expected_version=body["expected_version"],
            use_own_hours=body.get("use_own_hours", UNSET),
            timezone=body.get("timezone", UNSET),
            working_hours=body.get("working_hours", UNSET),
        )
        return _respond(result.target)


class MemberUnavailableView(NoStoreMixin, _AvailabilityErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # write_services decides
    parser_classes = [JSONParser]

    @extend_schema(
        request=UnavailableSerializer,
        responses={
            200: OpenApiResponse(AvailabilitySettingsSerializer, description="The settings after the change (or none)."),
            400: ERROR, 403: ERROR, 404: ERROR,
        },
    )
    def put(self, request, company_id, membership_id):
        """
        "Go unavailable" (true) or back (false): no new leads while unavailable; appointments are
        not affected. Idempotent; no version needed.
        """
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with unavailable.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - {"unavailable"}:
            return _error("Only unavailable can be sent.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        if "unavailable" not in body:
            return _error("unavailable is required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        result = set_unavailable(Actor.api(request.membership), request.company.pk, membership_id, body["unavailable"])
        return _respond(result.target)


# --- time off (Phase 2c) --------------------------------------------------------------------------
#
#     GET  .../members/{membership_id}/time-off/                         any active member
#     POST .../members/{membership_id}/time-off/                         write_services' matrix
#     PATCH .../members/{membership_id}/time-off/{time_off_id}/          write_services' matrix
#     POST .../members/{membership_id}/time-off/{time_off_id}/cancel/    write_services' matrix
#
# Extra errors: 404 ``time_off_not_found`` (also for another member's or company's entry);
# 409 ``time_off_not_editable`` and ``time_off_cancelled``; 400 ``invalid_date``, ``invalid_effect``,
# ``note_too_long``, ``backdated``, ``too_far_ahead``, ``too_long``, ``dates_out_of_order`` and,
# for the list, ``invalid_range``.

TIME_OFF_CREATE_FIELDS = {"starts_on", "ends_on", "effect", "note"}
TIME_OFF_EDIT_FIELDS = {"expected_version", "starts_on", "ends_on", "effect", "note"}


def _target_or_404(company_id, membership_id):
    target = availability_member(company_id, membership_id)
    if target is None:
        raise AccessValidationError("member_not_found", "No such member.")
    return target


def _flag(raw, name):
    if raw is None or raw == "false":
        return False
    if raw == "true":
        return True
    raise AccessValidationError("invalid_request", f"{name} must be true or false.")


def _entry_response(target, entry, http=status.HTTP_200_OK):
    return Response(time_off_payload(entry, member_today(target)), status=http)


class MemberTimeOffListView(NoStoreMixin, _AvailabilityErrorsMixin, CompanyGenericAPIView):
    permission_required = MEMBER_ONLY  # reads: any active member; writes: write_services decides
    parser_classes = [JSONParser]
    queryset = MemberTimeOff.objects.none()  # replaced per request; keeps the model known
    filter_backends = []

    def get_queryset(self):
        params = self.request.query_params
        start = parse_date(params["from"], "from") if "from" in params else None
        end = parse_date(params["to"], "to") if "to" in params else None
        if start is not None and end is not None and start > end:
            raise AccessValidationError("invalid_range", "from must be on or before to.")
        include_cancelled = _flag(params.get("include_cancelled"), "include_cancelled")
        return self._scoped(list_time_off(self.target, include_cancelled=include_cancelled, start=start, end=end))

    @extend_schema(
        parameters=[
            OpenApiParameter("include_cancelled", OpenApiTypes.BOOL, description="Also cancelled entries (default false)."),
            OpenApiParameter("from", OpenApiTypes.DATE, description="Only entries that end on or after this date."),
            OpenApiParameter("to", OpenApiTypes.DATE, description="Only entries that start on or before this date."),
        ],
        responses={200: TimeOffSerializer(many=True), 400: ERROR, 403: ERROR, 404: ERROR},
    )
    def get(self, request, company_id, membership_id):
        """A member's time off, by start date, 25 a page. Entries overlapping from..to when given."""
        self.target = _target_or_404(request.company.pk, membership_id)
        page = self.paginate_queryset(self.get_queryset())
        today = member_today(self.target)
        return self.get_paginated_response([time_off_payload(entry, today) for entry in page])

    @extend_schema(
        request=TimeOffCreateSerializer,
        responses={201: TimeOffSerializer, 400: ERROR, 403: ERROR, 404: ERROR},
    )
    def post(self, request, company_id, membership_id):
        """New time off. Entries may overlap; there is no approval."""
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with starts_on, ends_on and effect.", "invalid_request",
                          status.HTTP_400_BAD_REQUEST)
        if set(body) - TIME_OFF_CREATE_FIELDS:
            return _error("Only starts_on, ends_on, effect and note can be sent.", "unknown_field",
                          status.HTTP_400_BAD_REQUEST)
        if not {"starts_on", "ends_on", "effect"} <= set(body):
            return _error("starts_on, ends_on and effect are required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        entry, result = create_time_off(
            Actor.api(request.membership), request.company.pk, membership_id,
            starts_on=body["starts_on"], ends_on=body["ends_on"], effect=body["effect"], note=body.get("note", ""),
        )
        return _entry_response(result.target, entry, status.HTTP_201_CREATED)


class MemberTimeOffDetailView(NoStoreMixin, _AvailabilityErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # write_services decides
    parser_classes = [JSONParser]

    @extend_schema(
        request=TimeOffEditSerializer,
        responses={200: TimeOffSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ERROR},
    )
    def patch(self, request, company_id, membership_id, time_off_id):
        """
        Change an entry as read at expected_version. Upcoming: any field. Ongoing: ends_on (yesterday
        at the earliest) and note only. Past and cancelled entries cannot change.
        """
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with expected_version.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - TIME_OFF_EDIT_FIELDS:
            return _error("Only expected_version, starts_on, ends_on, effect and note can be sent.", "unknown_field",
                          status.HTTP_400_BAD_REQUEST)
        if "expected_version" not in body:
            return _error("expected_version is required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        fields = {name: body[name] for name in ("starts_on", "ends_on", "effect", "note") if name in body}
        entry, result = edit_time_off(
            Actor.api(request.membership), request.company.pk, membership_id, time_off_id,
            expected_version=body["expected_version"], **fields,
        )
        return _entry_response(result.target, entry)


class MemberTimeOffCancelView(NoStoreMixin, _AvailabilityErrorsMixin, CompanyAPIView):
    permission_required = MEMBER_ONLY  # write_services decides
    parser_classes = [JSONParser]

    @extend_schema(
        request=TimeOffCancelSerializer,
        responses={200: TimeOffSerializer, 400: ERROR, 403: ERROR, 404: ERROR, 409: ERROR},
    )
    def post(self, request, company_id, membership_id, time_off_id):
        """Cancel an upcoming entry (kept, marked cancelled). Started time off is shortened instead."""
        body = request.data
        if not isinstance(body, dict):
            return _error("Send a JSON object with expected_version.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        if set(body) - {"expected_version"}:
            return _error("Only expected_version can be sent.", "unknown_field", status.HTTP_400_BAD_REQUEST)
        if "expected_version" not in body:
            return _error("expected_version is required.", "invalid_request", status.HTTP_400_BAD_REQUEST)
        entry, result = cancel_time_off(
            Actor.api(request.membership), request.company.pk, membership_id, time_off_id,
            expected_version=body["expected_version"],
        )
        return _entry_response(result.target, entry)
