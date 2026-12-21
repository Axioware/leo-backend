"""
Email tokens: one-time links for verifying an email address and resetting a password.

Same pattern as invitations: only the SHA-256 digest of the 256-bit token is stored,
the raw token exists only in the emailed link, a token works once, and issuing a new
one for the same user and purpose retires the previous (a partial unique index allows
one live token per user and purpose). WRITE PATH: ``apps.authn.services`` only.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower


class EmailToken(models.Model):
    class Purpose(models.TextChoices):
        VERIFY_EMAIL = "verify_email", "Verify email"
        PASSWORD_RESET = "password_reset", "Password reset"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", db_index=False
    )
    purpose = models.CharField(max_length=20, choices=Purpose.choices)
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)  # consumed or superseded
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(purpose__in=["verify_email", "password_reset"]),
                name="authn_emailtoken_purpose_valid",
            ),
            models.UniqueConstraint(
                fields=["user", "purpose"], condition=Q(used_at__isnull=True),
                name="authn_one_live_token_per_user_purpose",
            ),
        ]
        indexes = [models.Index(fields=["user", "purpose"], name="authn_emailtoken_user_idx")]

    def __str__(self):
        return f"{self.purpose} token {self.pk}"


class PendingRegistration(models.Model):
    """
    A request to register an address, waiting for its owner to prove ownership.

    No account, company, membership or audit entry exists until the link is used. The row
    holds only the address and the digest of a 256-bit token: the PASSWORD and everything
    else are chosen by whoever holds the emailed link, never by the requester, so a
    stranger who asks for someone else's address gets nothing usable.

    One live (unspent) link per address: a partial unique index. A new request retires the
    previous link; a concurrent loser hits the index and leaves the winner's link alone.
    WRITE PATH: ``apps.authn.services`` only.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.CharField(max_length=254)  # apps.accounts.managers.normalize_email form
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)  # completed or superseded
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["email"], condition=Q(used_at__isnull=True),
                name="authn_one_live_registration_per_email",
            ),
            models.CheckConstraint(condition=~Q(email=""), name="authn_pendingregistration_email_not_blank"),
            models.CheckConstraint(
                condition=Q(email=Lower("email")),
                name="authn_pendingregistration_email_lowercase",
            ),
        ]

    def __str__(self):
        return f"pending registration {self.pk}"
