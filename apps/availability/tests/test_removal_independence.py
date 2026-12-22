"""
Stage 11.4 Phase 1 and Stage 11.3: availability rows are preserved by member removal and play no
part in the removal preview or its version. Stage 11.3 is unchanged.
"""

from datetime import date, time

import pytest
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.availability.models import AvailabilityChangeLog, MemberAvailability, MemberTimeOff, MemberWorkingHours
from apps.availability.services import availability_at
from apps.members import removal

from .support import hours, settings_for, time_off

pytestmark = pytest.mark.django_db


def version_of(member):
    member.refresh_from_db()
    return removal.removal_version(member, removal.holdings(member))


def test_availability_rows_do_not_change_the_removal_version_or_holdings(world):
    before = version_of(world["user"])
    held = removal.holdings(world["user"])
    settings_for(world["user"], use_own_hours=True, unavailable_since=timezone.now())
    hours(world["user"], 0, time(9), time(17))
    entry = time_off(world["user"], date(2030, 1, 1))
    AvailabilityChangeLog.objects.create(
        target=world["user"], kind="time_off_created", source="system", time_off=entry,
    )
    assert version_of(world["user"]) == before
    assert removal.holdings(world["user"]) == held


def test_removal_preserves_availability_rows(world):
    a = settings_for(world["user"], use_own_hours=True, timezone="Asia/Karachi",
                     unavailable_since=timezone.now())
    w = hours(world["user"], 0, time(9), time(17))
    t = time_off(world["user"], date(2030, 1, 1))
    snapshot = lambda: (  # noqa: E731
        list(MemberAvailability.objects.values()),
        list(MemberWorkingHours.objects.values()),
        list(MemberTimeOff.objects.values()),
        AvailabilityChangeLog.objects.count(),
    )
    before = snapshot()
    removal.remove_member(
        Actor.api(world["admin"]), world["c1"].pk, world["user"].pk,
        expected_version=version_of(world["user"]),
    )
    world["user"].refresh_from_db()
    assert world["user"].status == "removed"
    assert snapshot() == before
    assert {a.pk, w.pk, t.pk} <= {
        *MemberAvailability.objects.values_list("pk", flat=True),
        *MemberWorkingHours.objects.values_list("pk", flat=True),
        *MemberTimeOff.objects.values_list("pk", flat=True),
    }
    with pytest.raises(AccessValidationError):
        availability_at(world["user"], timezone.now())
