"""
Stage 11.4: member availability and time off. Three separate things, never one status:

  A. normal working hours   ``MemberAvailability.use_own_hours`` + ``MemberWorkingHours``
  B. "Go unavailable"       ``MemberAvailability.unavailable_since`` (open-ended, manual)
  C. time off               ``MemberTimeOff`` (inclusive local dates, one of three effects)

Everything is company-scoped. Each membership reference is also covered by a composite foreign
key ``(company_id, <membership>_id) -> accounts_companymembership(company_id, id)`` added by the
migration, so PostgreSQL itself refuses a row that mixes companies. ``save()`` fills ``company``
from the membership and refuses a mismatch before the database sees it.

Records are kept when a member is removed (Stage 11.3 neither reads nor writes them).
``AvailabilityChangeLog`` is append-only (ORM guards here, a PostgreSQL trigger in the migration).

Every change goes through the write services (``write_services`` for settings and "Go
unavailable", ``time_off`` for time off), which lock the company row first, check suspension,
re-check actor and target under the lock, and write one log row per real change.
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

from apps.access import actors
from apps.access.models import AppendOnlyViolation
from apps.accounts.models import Company, CompanyMembership, User
from apps.common.models import UUIDModel

from .constants import NOTE_MAX_LENGTH, TIME_OFF_EFFECTS
from .validators import validate_optional_iana_timezone


def _check_company(instance, *names):
    """Fill ``company`` from the membership and refuse references to another company."""
    if instance.company_id is None:
        instance.company_id = getattr(instance, names[0]).company_id
    for name in names:
        if getattr(instance, f"{name}_id") is not None and getattr(instance, name).company_id != instance.company_id:
            raise ValidationError(f"{name} belongs to a different company.", code="cross_company")


class MemberAvailability(UUIDModel):
    """
    At most one row per membership, created on the first change. No row means the defaults: no
    personal hours (``within_hours`` is None), the company's time zone, and not unavailable.
    Workspace hours are not implemented.
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    membership = models.OneToOneField(CompanyMembership, on_delete=models.PROTECT, related_name="availability")
    use_own_hours = models.BooleanField(default=False)
    # Empty: use the company's time zone.
    timezone = models.CharField(max_length=64, blank=True, default="", validators=[validate_optional_iana_timezone])
    # "Go unavailable": set while the member is unavailable, null otherwise. Who set it is in the log.
    unavailable_since = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(timezone=models.functions.Trim("timezone")),
                name="availability_ma_timezone_trimmed",
            ),
        ]

    def __str__(self):
        return f"availability of {self.membership_id}"

    def save(self, *args, **kwargs):
        _check_company(self, "membership")
        super().save(*args, **kwargs)


class MemberWorkingHours(UUIDModel):
    """
    One personal interval per weekday (Python numbering, Monday = 0). Used only while
    ``MemberAvailability.use_own_hours`` is on; kept when it is switched off. A disabled day may
    keep its saved times but is never working time. No overnight intervals.
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="working_hours", db_index=False,
    )
    weekday = models.PositiveSmallIntegerField()
    enabled = models.BooleanField(default=False)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["membership", "weekday"], name="availability_wh_membership_weekday_unique"),
            models.CheckConstraint(condition=Q(weekday__gte=0, weekday__lte=6), name="availability_wh_weekday_valid"),
            models.CheckConstraint(
                condition=Q(enabled=False) | Q(start_time__isnull=False, end_time__isnull=False),
                name="availability_wh_enabled_needs_times",
            ),
            models.CheckConstraint(
                condition=Q(start_time__isnull=True) | Q(end_time__isnull=True) | Q(start_time__lt=F("end_time")),
                name="availability_wh_start_before_end",
            ),
        ]

    def __str__(self):
        return f"weekday {self.weekday} of {self.membership_id}"

    def save(self, *args, **kwargs):
        _check_company(self, "membership")
        super().save(*args, **kwargs)


class MemberTimeOff(UUIDModel):
    """
    Time off: inclusive LOCAL dates, read in the member's effective time zone at query time
    (never converted to fixed UTC instants), with one of three effects. Entries may overlap;
    their restrictions combine. Cancelled entries keep their row: ``cancelled_at`` set means
    cancelled (there is deliberately no status field).
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="time_off", db_index=False,
    )
    starts_on = models.DateField()
    ends_on = models.DateField()
    effect = models.CharField(max_length=32, choices=[(e, e) for e in TIME_OFF_EFFECTS])
    note = models.CharField(max_length=NOTE_MAX_LENGTH, blank=True, default="")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(ends_on__gte=F("starts_on")), name="availability_to_dates_ordered"),
            models.CheckConstraint(condition=Q(effect__in=TIME_OFF_EFFECTS), name="availability_to_effect_valid"),
            models.CheckConstraint(
                condition=Q(cancelled_at__isnull=True) | Q(cancelled_at__gte=F("created_at")),
                name="availability_to_cancelled_after_created",
            ),
            # Target of the audit log's composite foreign key.
            models.UniqueConstraint(fields=["company", "id"], name="availability_to_company_id_unique"),
        ]
        indexes = [
            models.Index(fields=["membership", "starts_on"], name="avail_to_member_start_idx"),
            models.Index(
                fields=["membership", "ends_on"], name="avail_to_active_idx",
                condition=Q(cancelled_at__isnull=True),
            ),
        ]

    def __str__(self):
        return f"{self.effect} {self.starts_on}..{self.ends_on} for {self.membership_id}"

    def save(self, *args, **kwargs):
        _check_company(self, "membership")
        super().save(*args, **kwargs)


class AvailabilityChangeLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AppendOnlyViolation("AvailabilityChangeLog is append-only.")

    def bulk_update(self, *args, **kwargs):
        raise AppendOnlyViolation("AvailabilityChangeLog is append-only.")

    def delete(self):
        raise AppendOnlyViolation("AvailabilityChangeLog is append-only.")

    delete.queryset_only = True


TIME_OFF_KINDS = ("time_off_created", "time_off_edited", "time_off_cancelled")
OTHER_KINDS = ("went_unavailable", "back_available", "hours_changed", "timezone_changed")


class AvailabilityChangeLog(UUIDModel):
    """
    Who changed a member's availability or time off, and when. Append-only, with the identity
    rules of AccessChangeLog, TeamChangeLog and MembershipJobRoleChangeLog. ``old_value`` and
    ``new_value`` are small JSON snapshots of what changed. Written only by ``write_services`` and
    ``time_off``, one row per real change, in the change's transaction.
    """

    class Kind(models.TextChoices):
        WENT_UNAVAILABLE = "went_unavailable", "Went unavailable"
        BACK_AVAILABLE = "back_available", "Available again"
        HOURS_CHANGED = "hours_changed", "Working hours changed"
        TIMEZONE_CHANGED = "timezone_changed", "Time zone changed"
        TIME_OFF_CREATED = "time_off_created", "Time off created"
        TIME_OFF_EDITED = "time_off_edited", "Time off edited"
        TIME_OFF_CANCELLED = "time_off_cancelled", "Time off cancelled"

    class Source(models.TextChoices):
        API = actors.API, "API"
        DJANGO_ADMIN = actors.DJANGO_ADMIN, "Django admin"
        SYSTEM = actors.SYSTEM, "System"

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    target = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="availability_log_entries", db_index=False,
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    time_off = models.ForeignKey(
        MemberTimeOff, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False,
    )
    actor = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False,
    )
    operator = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False,
    )
    source = models.CharField(max_length=20, choices=Source.choices)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AvailabilityChangeLogQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=[*OTHER_KINDS, *TIME_OFF_KINDS]), name="availability_log_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(source__in=[actors.API, actors.DJANGO_ADMIN, actors.SYSTEM]),
                name="availability_log_source_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(source="api", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=True, operator__isnull=False)
                    | Q(source="system", actor__isnull=True, operator__isnull=True)
                ),
                name="availability_log_identity_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind__in=TIME_OFF_KINDS, time_off__isnull=False)
                    | Q(kind__in=OTHER_KINDS, time_off__isnull=True)
                ),
                name="availability_log_time_off_matches_kind",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "created_at"], name="avail_log_company_idx"),
            models.Index(fields=["target", "created_at"], name="avail_log_target_idx"),
        ]

    def __str__(self):
        return f"{self.kind} on {self.target_id}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyViolation("AvailabilityChangeLog is append-only.")
        _check_company(self, "target", "actor", "time_off")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation("AvailabilityChangeLog is append-only.")
