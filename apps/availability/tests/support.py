"""Small builders shared by the availability tests (SQLite and PostgreSQL)."""

from datetime import time

from apps.availability.models import MemberAvailability, MemberTimeOff, MemberWorkingHours


def settings_for(member, **fields):
    return MemberAvailability.objects.create(membership=member, **fields)


def hours(member, weekday, start=None, end=None, *, enabled=True):
    return MemberWorkingHours.objects.create(
        membership=member, weekday=weekday, enabled=enabled,
        start_time=start, end_time=end,
    )


def nine_to_five(member, days=range(5)):
    return [hours(member, d, time(9), time(17)) for d in days]


def time_off(member, starts_on, ends_on=None, effect="no_new_leads", *, cancelled=False, **fields):
    entry = MemberTimeOff.objects.create(
        membership=member, starts_on=starts_on, ends_on=ends_on or starts_on, effect=effect, **fields,
    )
    if cancelled:  # after creation: cancelled_at may not precede created_at
        entry.cancelled_at = entry.created_at
        entry.save(update_fields=["cancelled_at"])
    return entry
