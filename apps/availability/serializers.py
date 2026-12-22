"""
Stage 11.4 Phase 2b and 2c: the availability settings and time-off representations, and the
request bodies (for the schema). Request bodies are validated by ``write_services`` and
``time_off`` (one implementation of the rules for every caller); these classes describe them.
"""

from rest_framework import serializers

from .constants import NOTE_MAX_LENGTH, TIME_OFF_EFFECTS
from .time_off import STATES, time_off_state, time_off_version
from .write_services import format_clock


class WorkingDaySerializer(serializers.Serializer):
    weekday = serializers.IntegerField(min_value=0, max_value=6, help_text="0 = Monday ... 6 = Sunday.")
    enabled = serializers.BooleanField()
    start_time = serializers.CharField(allow_null=True, help_text='"HH:MM", 24-hour; null for none.')
    end_time = serializers.CharField(allow_null=True, help_text='"HH:MM", 24-hour; after start_time.')


class AvailabilitySettingsSerializer(serializers.Serializer):
    membership_id = serializers.UUIDField()
    use_own_hours = serializers.BooleanField()
    timezone = serializers.CharField(allow_blank=True, help_text='The member\'s own IANA zone; "" means the company\'s.')
    effective_timezone = serializers.CharField()
    timezone_source = serializers.ChoiceField(choices=["member", "company", "utc_fallback"])
    unavailable = serializers.BooleanField(help_text='"Go unavailable": no new leads while true.')
    unavailable_since = serializers.DateTimeField(allow_null=True)
    working_hours = WorkingDaySerializer(many=True, help_text="Always seven days, Monday first.")
    version = serializers.CharField(help_text="Send it back as expected_version to change these settings.")


def settings_payload(target, settings, version):
    """The response body for ``target``'s ``settings`` (an AvailabilitySettings)."""
    return AvailabilitySettingsSerializer({
        "membership_id": target.pk,
        "use_own_hours": settings.use_own_hours,
        "timezone": settings.timezone,
        "effective_timezone": settings.effective_timezone,
        "timezone_source": settings.timezone_source,
        "unavailable": settings.unavailable_since is not None,
        "unavailable_since": settings.unavailable_since,
        "working_hours": [
            {"weekday": d.weekday, "enabled": d.enabled, "start_time": format_clock(d.start_time), "end_time": format_clock(d.end_time)}
            for d in settings.working_hours
        ],
        "version": version,
    }).data


class AvailabilityPatchSerializer(serializers.Serializer):
    """PATCH body. Only ``expected_version`` is required; nothing else sent is a no-op."""

    expected_version = serializers.CharField(min_length=64, max_length=64)
    use_own_hours = serializers.BooleanField(required=False)
    timezone = serializers.CharField(required=False, allow_blank=True, max_length=64)
    working_hours = WorkingDaySerializer(many=True, required=False, help_text="Exactly seven days, one per weekday.")


class UnavailableSerializer(serializers.Serializer):
    unavailable = serializers.BooleanField()


# --- time off (Phase 2c) ------------------------------------------------------------------------


class TimeOffSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    starts_on = serializers.DateField(help_text="First day off (the member's local date).")
    ends_on = serializers.DateField(help_text="Last day off, included.")
    effect = serializers.ChoiceField(choices=list(TIME_OFF_EFFECTS))
    note = serializers.CharField(allow_blank=True)
    cancelled_at = serializers.DateTimeField(allow_null=True)
    state = serializers.ChoiceField(
        choices=list(STATES), help_text="From the member's effective time zone at the time of the request.",
    )
    version = serializers.CharField(help_text="Send it back as expected_version to edit or cancel this entry.")
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


def time_off_payload(entry, today):
    """The representation of ``entry``; ``today`` is the member's local date for ``state``."""
    return TimeOffSerializer({
        "id": entry.pk, "starts_on": entry.starts_on, "ends_on": entry.ends_on, "effect": entry.effect,
        "note": entry.note, "cancelled_at": entry.cancelled_at, "state": time_off_state(entry, today),
        "version": time_off_version(entry), "created_at": entry.created_at, "updated_at": entry.updated_at,
    }).data


class TimeOffCreateSerializer(serializers.Serializer):
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    effect = serializers.ChoiceField(choices=list(TIME_OFF_EFFECTS))
    note = serializers.CharField(required=False, allow_blank=True, max_length=NOTE_MAX_LENGTH)


class TimeOffEditSerializer(serializers.Serializer):
    """PATCH body. Only ``expected_version`` is required; nothing else sent is a no-op."""

    expected_version = serializers.CharField(min_length=64, max_length=64)
    starts_on = serializers.DateField(required=False)
    ends_on = serializers.DateField(required=False)
    effect = serializers.ChoiceField(choices=list(TIME_OFF_EFFECTS), required=False)
    note = serializers.CharField(required=False, allow_blank=True, max_length=NOTE_MAX_LENGTH)


class TimeOffCancelSerializer(serializers.Serializer):
    expected_version = serializers.CharField(min_length=64, max_length=64)
