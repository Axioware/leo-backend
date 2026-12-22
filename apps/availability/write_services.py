"""
Stage 11.4 Phase 2b: changing a member's availability settings and "Go unavailable".

  availability_member(company_id, membership_id)            -> the member, or None (reads)
  settings_version(membership_id, settings)                 -> 64 hex characters
  update_availability_settings(actor, company_id, membership_id, *, expected_version, ...)
  set_unavailable(actor, company_id, membership_id, unavailable)

Time off (Phase 2c) is written by ``time_off`` (create, edit, cancel), which reuses this module's
unit of work (``_open_availability_change``), authorization and audit identity.

Who may change what (approved Phase 2 matrix; LEO: "the person, an admin, or a manager (not for
an admin)", company-wide). Decided from access levels and EFFECTIVE permissions, never from job
role names:

  * an Admin: any active member of the company, themselves and other Admins included;
  * a User holding ``team.manage_availability``: themselves and any non-Admin member
    (other managers included); an Admin target is ``only_admin_manages_admin``;
  * a User without it: themselves only (``not_authorized`` for anyone else);
  * a Read Only member: nobody, themselves included (``read_only_cannot_modify``);
  * ``Actor.system()`` and platform operators (``Actor.django_admin``): trusted, as in the
    access services. Every other rule still applies to them.

Reading is open to every active member of the company (the view's business, not this module's).

The target must be an ACTIVE membership of an ACTIVE account of the company, else
``member_not_found`` (pending, removed, disabled, unknown and other-company members look alike).

One unit of work (``_open_availability_change``), inside ``transaction.atomic()``:

  1. the target is looked up without locks (a cheap ``member_not_found``);
  2. the company row is locked ``FOR NO KEY UPDATE``: the lock every access, status, override,
     job-role, team, invitation and removal writer takes first;
  3. a suspended company is refused (``company_suspended``), from the locked row, for every actor;
  4. the target is read again under the lock;
  5. the acting membership is read again under the lock: ACTIVE, in this company, with an active
     account, else ``actor_inactive``; its stored overrides are read in the same pass when its
     permissions decide the answer;
  6. authorization (above).

Then the caller locks ``MemberAvailability`` (``FOR UPDATE``; created only when a change needs
it, which the company lock makes race-free and the one-row-per-member constraint backs up), then
``MemberWorkingHours`` in weekday order, compares ``expected_version`` (after authorization, as
in Stage 11.3), applies the change and writes one AvailabilityChangeLog row per kind of real
change, all in the same transaction. A request that changes nothing writes nothing.

Who else writes what these checks read, and whether they take the company lock first:
  * membership status and access level: ``apps.access.services`` (``_open``) and Stage 11.3
    removal: yes;
  * permission overrides: ``apps.access.services._apply_overrides``: yes;
  * company suspension: only the Django admin (``CompanyAdmin``, a plain ``save()``). It takes no
    explicit lock, but its UPDATE of the company row conflicts with the ``FOR NO KEY UPDATE`` held
    here, so it waits for this transaction, or this one waits for it and then reads the
    committed status. Serialized;
  * an account's ``is_active``: the Django admin and the account services, WITHOUT the company
    lock. An actor or target disabled at the same moment as an availability change may see that
    change commit. The same accepted limitation as Stages 11.1 to 11.3;
  * a permission's ``is_active`` (catalog sync): without the company lock. A retired code's
    override stops counting; ``team.manage_availability`` is in the registry, so it is not retired
    by a sync of this code base.

The settings ``version`` covers what a PATCH changes: ``use_own_hours``, the stored time zone and
the seven days (a missing day reads as disabled with no times, which is what it means). It
deliberately leaves out ``unavailable_since``, so going unavailable never makes a settings edit
stale, and the company's time zone, which a PATCH does not change.

Times are "HH:MM" (24-hour). Seconds are refused (``seconds_not_allowed``) here and in the view;
the database column could hold them, so no migration was needed.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import time

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone as django_tz

from apps.access import actors, resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import MembershipPermission
from apps.accounts.models import Company, CompanyMembership, User
from apps.common.retry import retry_on_deadlock

from .constants import WEEKDAYS
from .models import AvailabilityChangeLog, MemberAvailability, MemberWorkingHours
from .services import AvailabilitySettings, DaySchedule, get_settings
from .validators import validate_optional_iana_timezone

VERSION_SCHEME = "availability-settings-v1"
MANAGE_AVAILABILITY = "team.manage_availability"
TIMEZONE_MAX_LENGTH = MemberAvailability._meta.get_field("timezone").max_length
DAY_FIELDS = frozenset({"weekday", "enabled", "start_time", "end_time"})

Status = CompanyMembership.Status
AccessLevel = CompanyMembership.AccessLevel
Kind = AvailabilityChangeLog.Kind

_HH_MM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_HH_MM_SS = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-9]{2}(?:\.[0-9]+)?")
_VERSION = re.compile(r"[0-9a-f]{64}")


class _Unset:
    def __repr__(self):
        return "UNSET"


UNSET = _Unset()  # "not sent": different from an explicit value


@dataclass(frozen=True)
class AvailabilityResult:
    """What a write did: the target (fresh), whether anything changed, the log rows written."""

    target: CompanyMembership
    changed: bool
    log_entries: tuple = field(default_factory=tuple)


@dataclass
class _Change:
    target: CompanyMembership
    actor_membership: CompanyMembership | None  # recorded as the actor (None: system/operator)
    operator: User | None  # recorded only for an operator without a membership here
    source: str

    def identity(self):
        return {"actor": self.actor_membership, "operator": self.operator, "source": self.source}


def _invalid(code, message):
    return AccessValidationError(code, message)


def _member_not_found():
    return AccessValidationError("member_not_found", "No such member.")


# --- reading ----------------------------------------------------------------------------------


def availability_member(company_id, membership_id):
    """The member whose availability may be read or changed, or None (see the module notes)."""
    return (
        CompanyMembership.objects.select_related("company")
        .filter(pk=membership_id, company_id=company_id, status=Status.ACTIVE, user__is_active=True)
        .first()
    )


def format_clock(value):
    """A stored time as the API shows it: "HH:MM", or the full ISO form if it carries seconds."""
    if value is None:
        return None
    if value.second or value.microsecond:
        return value.isoformat()
    return value.strftime("%H:%M")


def _day_state(day):
    return [day.weekday, day.enabled, format_clock(day.start_time), format_clock(day.end_time)]


def settings_version(membership_id, settings):
    """SHA-256 over the settings a PATCH can change (see the module notes)."""
    state = {
        "scheme": VERSION_SCHEME,
        "membership": str(membership_id),
        "use_own_hours": settings.use_own_hours,
        "timezone": settings.timezone,
        "working_hours": [_day_state(day) for day in settings.working_hours],
    }
    text = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


# --- input validation (before any lock; the same rules for every caller) ----------------------


def _parse_clock(value, where):
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("invalid_time", f"{where} must be a time as HH:MM, or null.")
    if _HH_MM.fullmatch(value):
        return time(int(value[:2]), int(value[3:5]))
    if _HH_MM_SS.fullmatch(value):
        raise _invalid("seconds_not_allowed", f"{where} must be HH:MM, without seconds.")
    raise _invalid("invalid_time", f"{where} must be a time as HH:MM (24-hour), or null.")


def _parse_day(entry):
    if not isinstance(entry, dict):
        raise _invalid("invalid_working_hours", "Each working_hours entry must be an object.")
    unknown = set(entry) - DAY_FIELDS
    if unknown:
        raise _invalid("unknown_field", "A working_hours entry takes weekday, enabled, start_time and end_time only.")
    missing = DAY_FIELDS - set(entry)
    if missing:
        raise _invalid(
            "invalid_working_hours",
            "Each working_hours entry needs weekday, enabled, start_time and end_time (null clears a time).",
        )
    weekday = entry["weekday"]
    if isinstance(weekday, bool) or not isinstance(weekday, int) or weekday not in WEEKDAYS:
        raise _invalid("invalid_weekday", "weekday must be 0 (Monday) to 6 (Sunday).")
    enabled = entry["enabled"]
    if not isinstance(enabled, bool):
        raise _invalid("invalid_working_hours", "enabled must be true or false.")
    start = _parse_clock(entry["start_time"], "start_time")
    end = _parse_clock(entry["end_time"], "end_time")
    if enabled and (start is None or end is None):
        raise _invalid("times_required", "An enabled day needs a start_time and an end_time.")
    if (start is None) != (end is None):
        raise _invalid("times_required", "Send both start_time and end_time, or neither (null clears both).")
    if start is not None and not start < end:
        raise _invalid("start_not_before_end", "start_time must be before end_time (no overnight hours).")
    return weekday, (enabled, start, end)


def _parse_week(value):
    """{weekday: (enabled, start, end)} for exactly the seven days, Monday = 0."""
    if not isinstance(value, list):
        raise _invalid("invalid_working_hours", "working_hours must be a list of the seven days.")
    week = {}
    for entry in value:
        weekday, day = _parse_day(entry)
        if weekday in week:
            raise _invalid("duplicate_weekday", f"weekday {weekday} is listed more than once.")
        week[weekday] = day
    if len(week) != len(WEEKDAYS):
        raise _invalid("working_hours_incomplete", "working_hours must list all seven days, 0 (Monday) to 6.")
    return week


def _parse_timezone(value):
    if not isinstance(value, str):
        raise _invalid("invalid_timezone", "timezone must be an IANA name, or \"\" for the company's.")
    if len(value) > TIMEZONE_MAX_LENGTH or value != value.strip():
        raise _invalid("invalid_timezone", "timezone must be an IANA name, or \"\" for the company's.")
    try:
        validate_optional_iana_timezone(value)
    except ValidationError:
        raise _invalid("invalid_timezone", "timezone must be an IANA name, or \"\" for the company's.") from None
    return value


def _parse_version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise _invalid("invalid_request", "expected_version must be the version you read (64 hexadecimal characters).")
    return value


# --- the unit of work -------------------------------------------------------------------------


def _actor_rows(membership):
    return list(
        MembershipPermission.objects.filter(company_id=membership.company_id, membership_id=membership.pk)
        .values_list("permission__code", "permission__is_active", "effect", "value")
    )


def _authorize(change):
    """The approved matrix (module notes). Trusted actors pass."""
    actor_m, target = change.actor_membership, change.target
    if change.source != actors.API:
        return
    if actor_m.access_level == AccessLevel.READ_ONLY:
        raise AccessDenied("read_only_cannot_modify", "Read Only members cannot change availability.")
    if actor_m.pk == target.pk or actor_m.access_level == AccessLevel.ADMIN:
        return
    allowed = resolver.resolve_values(actor_m.access_level, True, _actor_rows(actor_m))[MANAGE_AVAILABILITY]
    if not allowed:
        raise AccessDenied("not_authorized", "You may change only your own availability.")
    if target.access_level == AccessLevel.ADMIN:
        raise AccessDenied("only_admin_manages_admin", "Only an Admin can change an Admin's availability.")


def _open_availability_change(actor, company_id, membership_id):
    """Steps 1 to 6 of the module notes. Call inside ``transaction.atomic()``."""
    if not isinstance(actor, actors.Actor):
        raise TypeError("actor must be an apps.access.actors.Actor")
    if availability_member(company_id, membership_id) is None:
        raise _member_not_found()
    company = Company.objects.select_for_update(no_key=True).get(pk=company_id)
    if company.status == Company.Status.SUSPENDED:
        raise AccessDenied("company_suspended", "This company is suspended.")
    target = availability_member(company_id, membership_id)
    if target is None:
        raise _member_not_found()

    actor_membership = operator = None
    if actor.source == actors.API:
        actor_membership = (
            CompanyMembership.objects.select_related("user").filter(pk=actor.membership_id).first()
        )
        if actor_membership is None or actor_membership.company_id != target.company_id:
            raise AccessDenied("cross_company", "Actor and target are in different companies.")
        if actor_membership.status != Status.ACTIVE or not actor_membership.user.is_active:
            raise AccessDenied("actor_inactive", "The acting membership is not active.")
    elif actor.source == actors.DJANGO_ADMIN:
        user = User.objects.filter(pk=actor.user_id).first()
        if not (user is not None and user.is_active and user.is_staff and user.has_perm(actors.OPERATOR_PERMISSION)):
            raise AccessDenied("operator_not_authorized", "Not authorized as a platform operator.")
        actor_membership = CompanyMembership.objects.filter(
            user_id=user.pk, company_id=target.company_id, status=Status.ACTIVE,
        ).first()
        operator = None if actor_membership is not None else user

    change = _Change(target, actor_membership, operator, actor.source)
    _authorize(change)
    return change


def _lock_availability(target):
    return MemberAvailability.objects.select_for_update().filter(
        company_id=target.company_id, membership_id=target.pk,
    ).first()


def _lock_week(target):
    """The stored days, locked in weekday order: {weekday: MemberWorkingHours}."""
    rows = MemberWorkingHours.objects.select_for_update().filter(
        company_id=target.company_id, membership_id=target.pk,
    ).order_by("weekday")
    return {row.weekday: row for row in rows}


def _log(change, kind, old, new):
    return AvailabilityChangeLog.objects.create(
        company_id=change.target.company_id, target=change.target, kind=kind,
        old_value=old, new_value=new, **change.identity(),
    )


def _stored_day(rows, weekday):
    row = rows.get(weekday)
    return (row.enabled, row.start_time, row.end_time) if row else (False, None, None)


def _day_json(day):
    enabled, start, end = day
    return {"enabled": enabled, "start_time": format_clock(start), "end_time": format_clock(end)}


def _current_settings(target, availability, rows):
    """The settings the version is computed from, read from the LOCKED rows."""
    return AvailabilitySettings(
        use_own_hours=availability.use_own_hours if availability else False,
        timezone=availability.timezone if availability else "",
        effective_timezone="",  # not part of the version
        timezone_source="",
        unavailable_since=None,  # not part of the version
        working_hours=tuple(DaySchedule(d, *_stored_day(rows, d)) for d in WEEKDAYS),
    )


# --- the services -----------------------------------------------------------------------------


@retry_on_deadlock
def update_availability_settings(
    actor, company_id, membership_id, *, expected_version, use_own_hours=UNSET, timezone=UNSET,
    working_hours=UNSET,
):
    """
    Change ``use_own_hours``, ``timezone`` and/or the seven ``working_hours`` of a member, as read
    at ``expected_version``. Fields left UNSET are not touched; nothing set at all is a no-op.

      * ``use_own_hours``: a bool. Switching it off keeps the saved days;
      * ``timezone``: an IANA name, or "" for the company's;
      * ``working_hours``: exactly seven entries, one per weekday (0 = Monday), each
        ``{"weekday", "enabled", "start_time", "end_time"}``. An enabled day needs both times,
        start before end. A disabled day keeps the times it is sent; ``null`` clears them.

    Errors: the validation codes above (400); ``member_not_found``; the authorization codes;
    ``company_suspended``; ``stale_version`` when the settings changed since they were read.
    Writes ``hours_changed`` (use_own_hours and/or days) and ``timezone_changed``, one row each,
    only for what really changed. Returns AvailabilityResult.
    """
    expected_version = _parse_version(expected_version)
    if use_own_hours is not UNSET and not isinstance(use_own_hours, bool):
        raise _invalid("invalid_request", "use_own_hours must be true or false.")
    if timezone is not UNSET:
        timezone = _parse_timezone(timezone)
    week = _parse_week(working_hours) if working_hours is not UNSET else None

    with transaction.atomic():
        change = _open_availability_change(actor, company_id, membership_id)
        target = change.target
        availability = _lock_availability(target)
        rows = _lock_week(target)
        if settings_version(target.pk, _current_settings(target, availability, rows)) != expected_version:
            raise AccessValidationError(
                "stale_version", "These availability settings changed since you read them. Reload them.",
            )

        old_own = availability.use_own_hours if availability else False
        old_zone = availability.timezone if availability else ""
        new_own = old_own if use_own_hours is UNSET else use_own_hours
        new_zone = old_zone if timezone is UNSET else timezone
        changed_days = {
            d: day for d, day in (week or {}).items() if day != _stored_day(rows, d)
        }

        if new_own == old_own and new_zone == old_zone and not changed_days:
            return AvailabilityResult(target, False)
        # Before anything is written: the row objects below are changed in place.
        old_days = {str(d): _day_json(_stored_day(rows, d)) for d in sorted(changed_days)}

        if availability is None:
            availability = MemberAvailability(membership=target)
        availability.use_own_hours, availability.timezone = new_own, new_zone
        availability.save()

        for weekday, (enabled, start, end) in sorted(changed_days.items()):
            row = rows.get(weekday) or MemberWorkingHours(membership=target, weekday=weekday)
            row.enabled, row.start_time, row.end_time = enabled, start, end
            row.save()

        entries = []
        if new_own != old_own or changed_days:
            old, new = {}, {}
            if new_own != old_own:
                old["use_own_hours"], new["use_own_hours"] = old_own, new_own
            if changed_days:
                old["days"] = old_days
                new["days"] = {str(d): _day_json(day) for d, day in sorted(changed_days.items())}
            entries.append(_log(change, Kind.HOURS_CHANGED, old, new))
        if new_zone != old_zone:
            entries.append(_log(change, Kind.TIMEZONE_CHANGED, {"timezone": old_zone}, {"timezone": new_zone}))
        return AvailabilityResult(target, True, tuple(entries))


@retry_on_deadlock
def set_unavailable(actor, company_id, membership_id, unavailable):
    """
    "Go unavailable" (``True``) or back (``False``). Idempotent: asking for the current state is
    a success that writes nothing. No version: it is one switch, and it is not part of the
    settings version. It stops new leads only; appointments are not affected (``availability_at``).
    Writes ``went_unavailable`` or ``back_available``. Returns AvailabilityResult.
    """
    if not isinstance(unavailable, bool):
        raise _invalid("invalid_request", "unavailable must be true or false.")
    with transaction.atomic():
        change = _open_availability_change(actor, company_id, membership_id)
        target = change.target
        availability = _lock_availability(target)
        since = availability.unavailable_since if availability else None
        if (since is not None) == unavailable:
            return AvailabilityResult(target, False)

        if availability is None:
            availability = MemberAvailability(membership=target)
        availability.unavailable_since = django_tz.now() if unavailable else None
        availability.save()

        new_since = availability.unavailable_since
        old = {"unavailable_since": since.isoformat() if since else None}
        new = {"unavailable_since": new_since.isoformat() if new_since else None}
        kind = Kind.WENT_UNAVAILABLE if unavailable else Kind.BACK_AVAILABLE
        return AvailabilityResult(target, True, (_log(change, kind, old, new),))


def settings_of(target):
    """``(AvailabilitySettings, version)`` of ``target``, read now (for responses)."""
    settings = get_settings(target)
    return settings, settings_version(target.pk, settings)
