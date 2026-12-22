"""
Stage 11.4: read services for member availability (Phase 1). Nothing here writes or locks.

  effective_timezone(membership, availability=None)  -> (name, source)
  get_settings(membership)                           -> AvailabilitySettings
  list_time_off(membership, ...)                     -> QuerySet of MemberTimeOff
  availability_at(membership, at)                    -> AvailabilityAt

Time zones. The effective time zone is the member's own when set, otherwise the company's. A
stored value that is not a valid IANA name (possible only by bypassing the validators) falls
back to the company's zone, then to UTC; ``source`` says which one applied ("member",
"company" or "utc_fallback"). Reading availability never fails because of stored data.

Time off is a range of inclusive LOCAL dates. It is read in the effective time zone at the
moment of the query and never converted to fixed UTC instants, so changing the member's or the
company's time zone changes which UTC instants an existing entry covers. Working hours compare
wall-clock time in that zone (start included, end excluded). Only instants are converted to
local time, never the reverse, so daylight-saving gaps and repeated hours cannot be ambiguous.

The write services live elsewhere: ``write_services`` (settings, working hours, time zone, "Go
unavailable") and ``time_off`` (time off). They lock the company row first, refuse a suspended
company, re-check actor and target under the lock, and write one AvailabilityChangeLog row per
real change, inside ``transaction.atomic()`` with ``@retry_on_deadlock``.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apps.access.exceptions import AccessValidationError
from apps.accounts.models import CompanyMembership

from .constants import BLOCKS_APPOINTMENTS, BLOCKS_NEW_LEADS, WEEKDAYS
from .models import MemberAvailability, MemberTimeOff, MemberWorkingHours

MEMBER, COMPANY, UTC_FALLBACK = "member", "company", "utc_fallback"


@dataclass(frozen=True)
class DaySchedule:
    weekday: int
    enabled: bool
    start_time: time | None
    end_time: time | None


@dataclass(frozen=True)
class AvailabilitySettings:
    use_own_hours: bool
    timezone: str  # as stored; "" means the company's
    effective_timezone: str
    timezone_source: str
    unavailable_since: datetime | None
    working_hours: tuple  # seven DaySchedule, Monday first; a missing day is disabled


@dataclass(frozen=True)
class TimeOffSpan:
    id: object
    starts_on: date
    ends_on: date
    effect: str


@dataclass(frozen=True)
class AvailabilityAt:
    membership_id: object
    at: datetime
    effective_timezone: str
    timezone_source: str
    local_date: date
    local_time: time
    manually_unavailable: bool
    applicable_time_off: tuple  # TimeOffSpan, ordered by start date, creation, id
    within_hours: bool | None  # None: no applicable working-hours schedule exists
    accepts_new_leads: bool
    accepts_appointments: bool


def _zone(name):
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _resolve_zone(member_zone, company_zone):
    """(ZoneInfo, name, source), from the member's zone, else the company's, else UTC."""
    for name, source in ((member_zone, MEMBER), (company_zone, COMPANY)):
        zone = _zone(name)
        if zone is not None:
            return zone, name, source
    return ZoneInfo("UTC"), "UTC", UTC_FALLBACK


def _availability_of(membership):
    return MemberAvailability.objects.filter(membership_id=membership.pk).first()


def effective_timezone(membership, availability=None):
    """(name, source) of the time zone ``membership``'s availability is read in."""
    availability = availability if availability is not None else _availability_of(membership)
    member_zone = availability.timezone if availability is not None else ""
    _, name, source = _resolve_zone(member_zone, membership.company.timezone)
    return name, source


def _week(membership):
    rows = {
        r.weekday: r for r in MemberWorkingHours.objects.filter(
            company_id=membership.company_id, membership_id=membership.pk,
        )
    }
    return tuple(
        DaySchedule(d, rows[d].enabled, rows[d].start_time, rows[d].end_time) if d in rows
        else DaySchedule(d, False, None, None)
        for d in WEEKDAYS
    )


def get_settings(membership):
    """``membership``'s availability settings, with the defaults when nothing is stored."""
    availability = _availability_of(membership)
    name, source = effective_timezone(membership, availability)
    return AvailabilitySettings(
        use_own_hours=availability.use_own_hours if availability else False,
        timezone=availability.timezone if availability else "",
        effective_timezone=name,
        timezone_source=source,
        unavailable_since=availability.unavailable_since if availability else None,
        working_hours=_week(membership),
    )


def list_time_off(membership, *, include_cancelled=False, start=None, end=None):
    """
    ``membership``'s time off, never another member's or company's. ``start`` / ``end`` (dates)
    keep the entries that overlap that range. Cancelled entries are left out unless asked for.
    """
    entries = MemberTimeOff.objects.filter(company_id=membership.company_id, membership_id=membership.pk)
    if not include_cancelled:
        entries = entries.filter(cancelled_at__isnull=True)
    if start is not None:
        entries = entries.filter(ends_on__gte=start)
    if end is not None:
        entries = entries.filter(starts_on__lte=end)
    return entries.order_by("starts_on", "created_at", "id")


def _within_hours(availability, membership, weekday, local_time):
    if availability is None or not availability.use_own_hours:
        return None  # no personal schedule; workspace hours do not exist yet
    day = MemberWorkingHours.objects.filter(
        company_id=membership.company_id, membership_id=membership.pk, weekday=weekday,
    ).first()
    if day is None or not day.enabled:
        return False  # a missing or disabled day is not working time (all seven off: always False)
    return day.start_time <= local_time < day.end_time


def availability_at(membership, at):
    """
    Whether ``membership`` takes new leads and appointments at the instant ``at``.

    Answers from the CURRENT settings: "Go unavailable" and working hours are read as they are
    now, whatever ``at`` is. Only ACTIVE memberships of active accounts are answered; anything
    else (pending, removed, disabled account, unknown) raises ``member_not_found``. Whether the
    company is suspended is not considered.

      accepts_new_leads    = not Go unavailable, and no time off that blocks new leads
                             (working hours never matter)
      accepts_appointments = within_hours is not False, and no time off that blocks
                             appointments (Go unavailable never matters: unconfirmed in LEO)
    """
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("availability_at needs an aware datetime.")
    member = (
        CompanyMembership.objects.select_related("company")
        .filter(pk=membership.pk, status=CompanyMembership.Status.ACTIVE, user__is_active=True)
        .first()
    )
    if member is None:
        raise AccessValidationError("member_not_found", "No such member.")

    availability = _availability_of(member)
    zone, zone_name, zone_source = _resolve_zone(
        availability.timezone if availability else "", member.company.timezone,
    )
    local = at.astimezone(zone)
    local_date, local_time = local.date(), local.time().replace(tzinfo=None)

    manually_unavailable = availability is not None and availability.unavailable_since is not None
    time_off = tuple(
        TimeOffSpan(e.id, e.starts_on, e.ends_on, e.effect)
        for e in list_time_off(member, start=local_date, end=local_date)
    )
    effects = {span.effect for span in time_off}
    within_hours = _within_hours(availability, member, local.weekday(), local_time)

    return AvailabilityAt(
        membership_id=member.pk,
        at=at,
        effective_timezone=zone_name,
        timezone_source=zone_source,
        local_date=local_date,
        local_time=local_time,
        manually_unavailable=manually_unavailable,
        applicable_time_off=time_off,
        within_hours=within_hours,
        accepts_new_leads=not manually_unavailable and not (effects & BLOCKS_NEW_LEADS),
        accepts_appointments=within_hours is not False and not (effects & BLOCKS_APPOINTMENTS),
    )
