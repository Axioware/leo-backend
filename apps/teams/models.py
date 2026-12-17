"""
Sales teams: a named group of company members, used to group and score people
and (in a later stage) to rotate new leads between teams. A team grants no
permission, visibility, ownership or ringing, and has no leader, type or status.

WRITE PATH: ``apps.teams.services`` (and ``apps.teams.links`` for offboarding).
Same-company relations are also enforced by composite foreign keys in
PostgreSQL (migration 0001).
"""

from django.db import models
from django.db.models import Q

from apps.access import actors
from apps.access.models import AppendOnlyViolation
from apps.accounts.models import Company, CompanyMembership
from apps.common.db import company_id_unique_constraint
from apps.common.models import TimeStampedModel, UUIDModel

NAME_MAX_LENGTH = 100


class Team(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="teams",
        db_index=False,  # covered by the (company, id) unique constraint
    )
    # Deliberately not unique: LEO states no rule about duplicate names.
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # NULL when created by the system.
    created_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True,
    )

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            company_id_unique_constraint("teams_team_company_id_unique"),
            models.CheckConstraint(condition=~Q(name=""), name="teams_team_name_not_blank"),
        ]

    def __str__(self):
        return self.name


class TeamMembership(UUIDModel):
    """One person on one team. No role and no status of its own."""

    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="+", db_index=False
    )
    team = models.ForeignKey(
        Team, on_delete=models.CASCADE, related_name="member_links",
        db_index=False,  # covered by the unique (team, membership) constraint
    )
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="team_links",
        db_index=False,  # covered by the (company, membership) index below
    )
    added_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True,
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "membership"], name="teams_teammembership_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["company", "membership"], name="teams_tm_company_member_idx"),
        ]

    def __str__(self):
        return f"{self.membership_id} on {self.team_id}"


class TeamChangeLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AppendOnlyViolation("TeamChangeLog is append-only.")

    def bulk_update(self, *args, **kwargs):
        raise AppendOnlyViolation("TeamChangeLog is append-only.")

    def delete(self):
        raise AppendOnlyViolation("TeamChangeLog is append-only.")

    delete.queryset_only = True


class TeamChangeLog(UUIDModel):
    """
    Who changed a team, and when. Append-only, like AccessChangeLog, with the
    same identity rules. ``team_id`` is a plain UUID because teams are really
    deleted. Audit only: nothing reads it for reporting.
    """

    class Kind(models.TextChoices):
        CREATED = "created", "Team created"
        RENAMED = "renamed", "Team renamed"
        DELETED = "deleted", "Team deleted"
        MEMBER_ADDED = "member_added", "Member added"
        MEMBER_REMOVED = "member_removed", "Member removed"

    class Source(models.TextChoices):
        API = actors.API, "API"
        DJANGO_ADMIN = actors.DJANGO_ADMIN, "Django admin"
        SYSTEM = actors.SYSTEM, "System"

    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="+", db_index=False
    )
    team_id = models.UUIDField()
    kind = models.CharField(max_length=20, choices=Kind.choices)
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    actor = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    operator = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    source = models.CharField(max_length=20, choices=Source.choices)
    old_value = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    new_value = models.CharField(max_length=NAME_MAX_LENGTH, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TeamChangeLogQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=["created", "renamed", "deleted", "member_added", "member_removed"]),
                name="teams_changelog_kind_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind__in=["member_added", "member_removed"], membership__isnull=False)
                    | Q(kind__in=["created", "renamed", "deleted"], membership__isnull=True)
                ),
                name="teams_changelog_member_matches_kind",
            ),
            models.CheckConstraint(
                condition=(
                    Q(source="api", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=True, operator__isnull=False)
                    | Q(source="system", actor__isnull=True, operator__isnull=True)
                ),
                name="teams_changelog_identity_valid",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "created_at"], name="teams_log_company_time_idx"),
        ]

    def __str__(self):
        return f"{self.kind} on {self.team_id}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyViolation("TeamChangeLog is append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation("TeamChangeLog is append-only.")
