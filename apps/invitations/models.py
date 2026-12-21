"""
Company invitations (Stage 9).

An invitation is a one-time, 48-hour offer to join a company with a chosen access
level, job roles and individual permission settings. Nothing is applied until it
is accepted. WRITE PATH: ``apps.invitations.services`` only.

Only a SHA-256 digest of the token is stored (see ``tokens``). The digest is
never serialized or shown in the admin.

Same-company relations are enforced by composite foreign keys in PostgreSQL
(migration 0001). At most one PENDING invitation exists per company and email
(partial unique index).

The status column is called ``state`` on purpose: the architecture test forbids
assigning ``.status`` outside the access services, because that name belongs to
CompanyMembership.
"""

from django.db import models
from django.db.models import Q

from apps.accounts.models import Company, CompanyMembership, JobRole
from apps.common.db import company_id_unique_constraint
from apps.common.models import TimeStampedModel, UUIDModel


class Invitation(UUIDModel, TimeStampedModel):
    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        REVOKED = "revoked", "Revoked"
        EXPIRED = "expired", "Expired"

    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="invitations",
        db_index=False,  # covered by the (company, id) unique constraint
    )
    # Lower-case, normalised (apps.accounts.managers.normalize_email).
    email = models.CharField(max_length=254)
    invited_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+", db_index=False,
    )
    access_level = models.CharField(
        max_length=20, choices=CompanyMembership.AccessLevel.choices,
        default=CompanyMembership.AccessLevel.USER,
    )
    # [{"code": ..., "effect": "grant"|"deny", "value": ...}], applied on acceptance
    # through apps.access.services (so the same rules and audit log apply).
    permissions = models.JSONField(default=list, blank=True)
    job_roles = models.ManyToManyField(
        JobRole, through="invitations.InvitationJobRole", related_name="+", blank=True
    )
    # The copy link (shown to the inviter). It can sign an existing account in to
    # the invitation, but it can never create an account: whoever holds it has not
    # proved they own ``email``.
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    # The emailed link (only ever sent to ``email``; never returned by the API).
    # Holding it proves the mailbox, so it alone may create the invitee's account.
    # NULL on invitations made before it existed: they have no emailed link until
    # one is sent (resend or send-link), and their copy link cannot create accounts.
    email_token_digest = models.CharField(
        max_length=64, unique=True, null=True, blank=True, editable=False
    )
    state = models.CharField(max_length=20, choices=State.choices, default=State.PENDING)
    expires_at = models.DateTimeField()
    email_sent_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )

    class Meta:
        ordering = ["-created_at", "id"]
        constraints = [
            company_id_unique_constraint("invitations_invitation_company_id_unique"),
            models.UniqueConstraint(
                fields=["company", "email"], condition=Q(state="pending"),
                name="invitations_one_pending_per_email",
            ),
            models.CheckConstraint(
                condition=Q(state__in=["pending", "accepted", "revoked", "expired"]),
                name="invitations_state_valid",
            ),
            models.CheckConstraint(
                condition=Q(access_level__in=["admin", "user", "read_only"]),
                name="invitations_access_level_valid",
            ),
            models.CheckConstraint(condition=~Q(email=""), name="invitations_email_not_blank"),
            # accepted <=> it names the membership it created and when.
            models.CheckConstraint(
                condition=(
                    Q(state="accepted", membership__isnull=False, accepted_at__isnull=False)
                    | (~Q(state="accepted") & Q(membership__isnull=True, accepted_at__isnull=True))
                ),
                name="invitations_accepted_matches_membership",
            ),
            # revoked <=> it records who and when.
            models.CheckConstraint(
                condition=(
                    Q(state="revoked", revoked_at__isnull=False, revoked_by__isnull=False)
                    | (~Q(state="revoked") & Q(revoked_at__isnull=True, revoked_by__isnull=True))
                ),
                name="invitations_revoked_matches_revoker",
            ),
        ]
        indexes = [
            models.Index(
                fields=["company", "state", "expires_at"], name="invitations_company_state_idx"
            ),
        ]

    def __str__(self):
        return f"invitation {self.pk} ({self.state})"


class InvitationJobRole(UUIDModel):
    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="+", db_index=False
    )
    invitation = models.ForeignKey(
        Invitation, on_delete=models.CASCADE, related_name="job_role_links", db_index=False
    )
    job_role = models.ForeignKey(
        JobRole, on_delete=models.PROTECT, related_name="+", db_index=False
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invitation", "job_role"], name="invitations_job_role_unique"
            ),
        ]
