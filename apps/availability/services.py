"""
Stage 11.4: read services for member availability (Phase 1), plus the Stage 11.5a batch read.
Nothing here writes or locks.

  effective_timezone(membership, availability=None)  -> (name, source)
  get_settings(membership)                           -> AvailabilitySettings
  list_time_off(membership, ...)                     -> QuerySet of MemberTimeOff
  availability_at(membership, at)                    -> AvailabilityAt
  availability_for(company, memberships, at)         -> {membership_id: AvailabilityAt}

``availability_at`` and ``availability_for`` build their answers with the same private core
(``_localise``, ``_hours_answer``, ``_compose``), so they cannot disagree.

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
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apps.access.exceptions import AccessValidationError
from apps.accounts.models import Company, CompanyMembership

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


def _hours_answer(availability, day_row, local_time):
    """
    ``within_hours`` from rows already read: None without a personal schedule (no settings row,
    or own hours off; workspace hours do not exist yet), False on a missing or disabled day.
    """
    if availability is None or not availability.use_own_hours:
        return None
    if day_row is None or not day_row.enabled:
        return False  # a missing or disabled day is not working time (all seven off: always False)
    return day_row.start_time <= local_time < day_row.end_time


def _within_hours(availability, membership, weekday, local_time):
    if availability is None or not availability.use_own_hours:
        return None  # no query: the day's row cannot matter
    day = MemberWorkingHours.objects.filter(
        company_id=membership.company_id, membership_id=membership.pk, weekday=weekday,
    ).first()
    return _hours_answer(availability, day, local_time)


@dataclass(frozen=True)
class _Local:
    """Where and when ``at`` falls for one member: the effective zone and the local wall clock."""
    zone_name: str
    zone_source: str
    local_date: date
    local_time: time
    weekday: int


def _localise(availability, company_zone, at):
    zone, name, source = _resolve_zone(availability.timezone if availability else "", company_zone)
    local = at.astimezone(zone)
    return _Local(name, source, local.date(), local.time().replace(tzinfo=None), local.weekday())


def _compose(member, at, local, availability, entries, within_hours):
    """
    The shared core of ``availability_at`` and ``availability_for``: one AvailabilityAt from rows
    already read. ``entries`` are the member's non-cancelled time off covering ``local.local_date``,
    ordered by start date, creation, id.
    """
    manually_unavailable = availability is not None and availability.unavailable_since is not None
    time_off = tuple(TimeOffSpan(e.id, e.starts_on, e.ends_on, e.effect) for e in entries)
    effects = {span.effect for span in time_off}
    return AvailabilityAt(
        membership_id=member.pk,
        at=at,
        effective_timezone=local.zone_name,
        timezone_source=local.zone_source,
        local_date=local.local_date,
        local_time=local.local_time,
        manually_unavailable=manually_unavailable,
        applicable_time_off=time_off,
        within_hours=within_hours,
        accepts_new_leads=not manually_unavailable and not (effects & BLOCKS_NEW_LEADS),
        accepts_appointments=within_hours is not False and not (effects & BLOCKS_APPOINTMENTS),
    )


def _require_aware(at, caller):
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"{caller} needs an aware datetime.")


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
    _require_aware(at, "availability_at")
    member = (
        CompanyMembership.objects.select_related("company")
        .filter(pk=membership.pk, status=CompanyMembership.Status.ACTIVE, user__is_active=True)
        .first()
    )
    if member is None:
        raise AccessValidationError("member_not_found", "No such member.")

    availability = _availability_of(member)
    local = _localise(availability, member.company.timezone, at)
    entries = list(list_time_off(member, start=local.local_date, end=local.local_date))
    within_hours = _within_hours(availability, member, local.weekday, local.local_time)
    return _compose(member, at, local, availability, entries, within_hours)


# --- Stage 11.5a: many members at one instant ------------------------------------------------

MAX_BATCH = 1000  # distinct membership IDs per call


def _as_uuid(value, what):
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise ValueError(f"availability_for: {what} must be a model instance or a UUID, got {type(value).__name__}.")


def _company_id(company):
    if isinstance(company, Company):
        return company.pk  # an unsaved instance has an id nothing matches: nobody is answered
    return _as_uuid(company, "company")


def _membership_ids(memberships):
    """Distinct membership UUIDs in first-seen order."""
    if isinstance(memberships, (str, bytes, CompanyMembership)):
        raise ValueError("availability_for: memberships must be an iterable of memberships or UUIDs.")
    ids = {}
    for item in memberships:
        pk = item.pk if isinstance(item, CompanyMembership) else _as_uuid(item, "each membership")
        ids.setdefault(pk, None)
        if len(ids) > MAX_BATCH:
            raise ValueError(f"availability_for: at most {MAX_BATCH} distinct memberships per call.")
    return list(ids)


def availability_for(company, memberships, at):
    """
    ``availability_at`` for many members of one company at the same instant, in at most four
    queries whatever their number. Read-only and lock-free.

    ``company`` is a Company or its UUID; only its id is used (the company's time zone is read
    fresh). ``memberships`` is an iterable of CompanyMembership instances and/or UUIDs (UUID
    strings accepted). Returns ``{membership_id: AvailabilityAt}``; each value equals what
    ``availability_at(member, at)`` returns at the same moment.

      - Keys follow the first occurrence of each id in ``memberships``; duplicates collapse.
      - Members that ``availability_at`` refuses (pending, removed, disabled account, unknown)
        and members of another company are LEFT OUT, never an error: a missing key means "not an
        active member of this company". A suspended company is still answered.
      - Empty input returns {} without a query. A naive ``at``, an element that is neither a
        membership nor a UUID, or more than ``MAX_BATCH`` distinct ids raise ValueError.

    Consistency. The answer is assembled from up to four SELECT statements. Under PostgreSQL's
    default READ COMMITTED isolation each statement sees its own snapshot, even inside
    ``transaction.atomic()``, so a write committed between two of them may be visible to the
    later ones only (for example a member's settings from before a change and their time off
    from after it). Each value is exact for what its statements saw. A caller that needs every
    value drawn from ONE snapshot must open a REPEATABLE READ (or SERIALIZABLE) transaction
    before its first query; this function does not change isolation and takes no locks.
    """
    _require_aware(at, "availability_for")
    company_id = _company_id(company)
    ids = _membership_ids(memberships)
    if not ids:
        return {}

    # Q1: who is answered. The company comes with it, so its time zone is current.
    members = {
        m.pk: m for m in CompanyMembership.objects.select_related("company").filter(
            pk__in=ids, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        )
    }
    if not members:
        return {}

    # Q2: settings rows (a member without one has the defaults).
    settings = {
        a.membership_id: a for a in MemberAvailability.objects.filter(
            company_id=company_id, membership_id__in=list(members),
        )
    }
    local = {pk: _localise(settings.get(pk), m.company.timezone, at) for pk, m in members.items()}

    # Q3: only for members using their own hours, and only the weekdays any of them needs (one
    # IN list for all of them, so a member's rows for another member's weekday may come back);
    # each member then uses only its own (membership, local weekday) row.
    own = {pk: local[pk].weekday for pk in members if settings.get(pk) and settings[pk].use_own_hours}
    day_rows = {}
    if own:
        day_rows = {
            (r.membership_id, r.weekday): r for r in MemberWorkingHours.objects.filter(
                company_id=company_id, membership_id__in=list(own), weekday__in=set(own.values()),
            )
        }

    # Q4: non-cancelled time off touching any member's local date (at one instant local dates
    # span at most three days), then kept per member for that member's own local date.
    dates = [here.local_date for here in local.values()]
    entries = {pk: [] for pk in members}
    for e in MemberTimeOff.objects.filter(
        company_id=company_id, membership_id__in=list(members), cancelled_at__isnull=True,
        ends_on__gte=min(dates), starts_on__lte=max(dates),
    ).order_by("membership_id", "starts_on", "created_at", "id"):
        if e.starts_on <= local[e.membership_id].local_date <= e.ends_on:
            entries[e.membership_id].append(e)

    result = {}
    for pk in ids:
        member = members.get(pk)
        if member is None:
            continue
        availability = settings.get(pk)
        within_hours = _hours_answer(
            availability, day_rows.get((pk, own[pk])) if pk in own else None, local[pk].local_time,
        )
        result[pk] = _compose(member, at, local[pk], availability, entries[pk], within_hours)
    return result
