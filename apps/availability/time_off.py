"""
Stage 11.4 Phase 2c: a member's time off.

  time_off_version(entry)                                     -> 64 hex characters
  time_off_state(entry, today)                                -> upcoming | ongoing | past | cancelled
  member_today(target)                                        -> the member's local date now
  create_time_off(actor, company_id, membership_id, *, starts_on, ends_on, effect, note="")
  edit_time_off(actor, company_id, membership_id, time_off_id, *, expected_version, ...)
  cancel_time_off(actor, company_id, membership_id, time_off_id, *, expected_version)

Who may change a member's time off, and the unit of work, are Phase 2b's, from the same code
(``write_services._open_availability_change``): company row locked first, suspension refused,
target and actor re-read under the lock, then the approved matrix. Reading is open to every
active member of the company (the view's business).

After authorization: the member's settings row is locked (``FOR UPDATE``, when it exists; never
created here) because its time zone decides "today"; then the entry (``FOR UPDATE``, filtered by
id, member and company, else ``time_off_not_found``); then ``expected_version`` is compared; then
"today" is taken in the member's effective time zone (member's, else the company's, else UTC:
Phase 1's fallback); then the state and date rules; then the write and its one audit row.

Dates are inclusive LOCAL dates (Phase 1). "Today" is the member's local date at the moment of
the request, so a time-zone change can move an entry between states.

  state       condition (not cancelled unless said)   edit                     cancel
  upcoming    starts_on > today                       any field                yes
  ongoing     starts_on <= today <= ends_on           ends_on and note only    no (shorten instead)
  past        ends_on < today                         no                       no
  cancelled   cancelled_at set                        no                       no

Rules for dates that are set (creation, and an upcoming entry's edit):
  * ``starts_on`` >= today (``backdated``) and <= today + 2 years (``too_far_ahead``);
  * ``ends_on`` >= ``starts_on`` (``dates_out_of_order``);
  * at most 366 days, both ends included (``too_long``).
An ongoing entry's new ``ends_on`` must be >= yesterday (``backdated``; yesterday ends it now,
turning it into a past entry), >= ``starts_on`` and within 366 days. Sending an unchanged value
for a field an ongoing entry may not change is accepted; a different one is
``time_off_not_editable`` (409).

Entries may overlap. There is no approval and no idempotency key (the project has none).

The entry ``version`` covers the entry's id, member, dates, effect, note and ``cancelled_at``:
everything an edit or a cancellation depends on or returns, and nothing else (not the member's
settings, not other entries). "Today" is not in it: it is re-evaluated on every write.
"""

import hashlib
import json
import re
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone as django_tz

from apps.access.exceptions import AccessValidationError
from apps.common.retry import retry_on_deadlock

from .constants import NOTE_MAX_LENGTH, TIME_OFF_EFFECTS
from .models import AvailabilityChangeLog, MemberAvailability, MemberTimeOff
from .services import _resolve_zone
from .write_services import (
    UNSET,
    AvailabilityResult,
    _invalid,
    _lock_availability,
    _open_availability_change,
    _parse_version,
)

VERSION_SCHEME = "time-off-v1"
MAX_DAYS = 366
MAX_YEARS_AHEAD = 2
UPCOMING, ONGOING, PAST, CANCELLED = "upcoming", "ongoing", "past", "cancelled"
STATES = (UPCOMING, ONGOING, PAST, CANCELLED)
Kind = AvailabilityChangeLog.Kind

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _now():
    """The current instant. One place, so tests can move "today" without touching the clock."""
    return django_tz.now()


# --- reading ----------------------------------------------------------------------------------


def _zone_of(target, availability):
    zone, _, _ = _resolve_zone(availability.timezone if availability else "", target.company.timezone)
    return zone


def member_today(target):
    """``target``'s local date now, in its effective time zone. ``target.company`` must be loaded."""
    availability = MemberAvailability.objects.filter(membership_id=target.pk).first()
    return _now().astimezone(_zone_of(target, availability)).date()


def time_off_state(entry, today):
    if entry.cancelled_at is not None:
        return CANCELLED
    if entry.ends_on < today:
        return PAST
    if entry.starts_on > today:
        return UPCOMING
    return ONGOING


def time_off_version(entry):
    state = {
        "scheme": VERSION_SCHEME,
        "id": str(entry.pk),
        "membership": str(entry.membership_id),
        "starts_on": entry.starts_on.isoformat(),
        "ends_on": entry.ends_on.isoformat(),
        "effect": entry.effect,
        "note": entry.note,
        "cancelled_at": entry.cancelled_at.isoformat() if entry.cancelled_at else None,
    }
    text = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def parse_date(value, name):
    """A strict ``YYYY-MM-DD`` date (``invalid_date`` otherwise)."""
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise _invalid("invalid_date", f"{name} must be a date as YYYY-MM-DD.")


# --- input validation -------------------------------------------------------------------------


def _parse_effect(value):
    if not isinstance(value, str) or value not in TIME_OFF_EFFECTS:
        raise _invalid("invalid_effect", f"effect must be one of {', '.join(TIME_OFF_EFFECTS)}.")
    return value


def _parse_note(value):
    if not isinstance(value, str):
        raise _invalid("invalid_request", "note must be text.")
    if len(value) > NOTE_MAX_LENGTH:
        raise _invalid("note_too_long", f"note can be at most {NOTE_MAX_LENGTH} characters.")
    return value


def _years_later(day, years):
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def _check_span(starts_on, ends_on):
    if ends_on < starts_on:
        raise _invalid("dates_out_of_order", "ends_on must be on or after starts_on.")
    if (ends_on - starts_on).days + 1 > MAX_DAYS:
        raise _invalid("too_long", f"Time off can be at most {MAX_DAYS} days long.")


def _check_new_dates(starts_on, ends_on, today):
    """The rules for dates being set: creation, or an upcoming entry's edit."""
    if starts_on < today:
        raise _invalid("backdated", "starts_on cannot be before today (the member's local date).")
    if starts_on > _years_later(today, MAX_YEARS_AHEAD):
        raise _invalid("too_far_ahead", f"starts_on can be at most {MAX_YEARS_AHEAD} years ahead.")
    _check_span(starts_on, ends_on)


def _snapshot(entry, fields=("starts_on", "ends_on", "effect", "note")):
    out = {}
    for name in fields:
        value = getattr(entry, name)
        out[name] = value.isoformat() if isinstance(value, date) else value
    return out


# --- the unit of work -------------------------------------------------------------------------


def _open(actor, company_id, membership_id):
    """Phase 2b's unit of work, then the settings row (its time zone decides "today")."""
    change = _open_availability_change(actor, company_id, membership_id)
    availability = _lock_availability(change.target)
    return change, _now().astimezone(_zone_of(change.target, availability)).date()


def _lock_entry(change, time_off_id):
    entry = (
        MemberTimeOff.objects.select_for_update()
        .filter(pk=time_off_id, company_id=change.target.company_id, membership_id=change.target.pk)
        .first()
    )
    if entry is None:
        raise AccessValidationError("time_off_not_found", "No such time off.")
    entry.membership = change.target  # the row locked above: saving needs no second read
    return entry


def _log_entry(change, kind, entry, old, new):
    """One audit row about ``entry`` (time-off kinds must name their entry)."""
    return AvailabilityChangeLog.objects.create(
        company_id=change.target.company_id, target=change.target, kind=kind, time_off=entry,
        old_value=old, new_value=new, **change.identity(),
    )


def _check_version(entry, expected_version):
    if time_off_version(entry) != expected_version:
        raise AccessValidationError("stale_version", "This time off changed since you read it. Reload it.")


# --- the services -----------------------------------------------------------------------------


@retry_on_deadlock
def create_time_off(actor, company_id, membership_id, *, starts_on, ends_on, effect, note=""):
    """
    New time off for a member (dates as ``date`` or "YYYY-MM-DD"). Writes ``time_off_created``.
    Returns ``(entry, AvailabilityResult)``.
    """
    starts_on = starts_on if isinstance(starts_on, date) else parse_date(starts_on, "starts_on")
    ends_on = ends_on if isinstance(ends_on, date) else parse_date(ends_on, "ends_on")
    effect, note = _parse_effect(effect), _parse_note(note)
    with transaction.atomic():
        change, today = _open(actor, company_id, membership_id)
        _check_new_dates(starts_on, ends_on, today)
        entry = MemberTimeOff(membership=change.target, starts_on=starts_on, ends_on=ends_on, effect=effect, note=note)
        entry.save()
        row = _log_entry(change, Kind.TIME_OFF_CREATED, entry, None, _snapshot(entry))
        return entry, AvailabilityResult(change.target, True, (row,))


@retry_on_deadlock
def edit_time_off(
    actor, company_id, membership_id, time_off_id, *, expected_version, starts_on=UNSET, ends_on=UNSET,
    effect=UNSET, note=UNSET,
):
    """
    Change an entry, as read at ``expected_version`` (state rules in the module notes). Fields
    left UNSET keep their value; nothing changed is a success that writes nothing. Writes
    ``time_off_edited`` with the changed fields only. Returns ``(entry, AvailabilityResult)``.
    """
    expected_version = _parse_version(expected_version)
    wanted = {}
    if starts_on is not UNSET:
        wanted["starts_on"] = parse_date(starts_on, "starts_on")
    if ends_on is not UNSET:
        wanted["ends_on"] = parse_date(ends_on, "ends_on")
    if effect is not UNSET:
        wanted["effect"] = _parse_effect(effect)
    if note is not UNSET:
        wanted["note"] = _parse_note(note)

    with transaction.atomic():
        change, today = _open(actor, company_id, membership_id)
        entry = _lock_entry(change, time_off_id)
        _check_version(entry, expected_version)
        state = time_off_state(entry, today)
        if state == CANCELLED:
            raise AccessValidationError("time_off_cancelled", "Cancelled time off cannot be changed.")
        if state == PAST:
            raise AccessValidationError("time_off_not_editable", "Past time off cannot be changed.")

        changed = {name: value for name, value in wanted.items() if value != getattr(entry, name)}
        if state == ONGOING and set(changed) - {"ends_on", "note"}:
            raise AccessValidationError(
                "time_off_not_editable", "Time off that has started: only ends_on and note can change.",
            )
        new_start = changed.get("starts_on", entry.starts_on)
        new_end = changed.get("ends_on", entry.ends_on)
        if state == UPCOMING and ({"starts_on", "ends_on"} & set(changed)):
            _check_new_dates(new_start, new_end, today)
        elif state == ONGOING and "ends_on" in changed:
            if new_end < today - timedelta(days=1):
                raise _invalid("backdated", "ends_on can be yesterday at the earliest (that ends the time off now).")
            _check_span(new_start, new_end)
        if not changed:
            return entry, AvailabilityResult(change.target, False)

        old = _snapshot(entry, sorted(changed))
        for name, value in changed.items():
            setattr(entry, name, value)
        entry.save(update_fields=[*changed, "updated_at"])
        row = _log_entry(change, Kind.TIME_OFF_EDITED, entry, old, _snapshot(entry, sorted(changed)))
        return entry, AvailabilityResult(change.target, True, (row,))


@retry_on_deadlock
def cancel_time_off(actor, company_id, membership_id, time_off_id, *, expected_version):
    """
    Cancel an UPCOMING entry, as read at ``expected_version``: ``cancelled_at`` is set and the row
    kept. An ongoing entry is shortened instead (``time_off_not_editable``), a past one cannot be
    cancelled (``time_off_not_editable``), a cancelled one neither (``time_off_cancelled``).
    Writes ``time_off_cancelled``. Returns ``(entry, AvailabilityResult)``.
    """
    expected_version = _parse_version(expected_version)
    with transaction.atomic():
        change, today = _open(actor, company_id, membership_id)
        entry = _lock_entry(change, time_off_id)
        _check_version(entry, expected_version)
        state = time_off_state(entry, today)
        if state == CANCELLED:
            raise AccessValidationError("time_off_cancelled", "This time off is already cancelled.")
        if state == ONGOING:
            raise AccessValidationError(
                "time_off_not_editable", "Time off that has started cannot be cancelled. Shorten it instead.",
            )
        if state == PAST:
            raise AccessValidationError("time_off_not_editable", "Past time off cannot be cancelled.")

        entry.cancelled_at = django_tz.now()  # the real clock: never before created_at
        entry.save(update_fields=["cancelled_at", "updated_at"])
        row = _log_entry(change, Kind.TIME_OFF_CANCELLED, entry, {"cancelled_at": None},
                         {"cancelled_at": entry.cancelled_at.isoformat()})
        return entry, AvailabilityResult(change.target, True, (row,))
