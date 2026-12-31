"""
Workspace provisioning: the one supported way to create a company together with its
first Admin.

``provision_workspace(owner, name)`` creates the company (status ``trial``) and the
owner's ACTIVE ADMIN membership. The membership is built exactly as every other
membership is: created pending with the defaults, its starting level recorded with
``record_membership_created``, raised with ``change_access_level`` and activated with
``set_membership_status``, all as the system actor through ``apps.access.services``.
The company also starts with ``JobRole.DEFAULT_ROLES`` (Stage 11.0, through
``apps.accounts.services.ensure_default_job_roles``), assigned to nobody, the owner included.
From Stage L1a it also starts with the default boards and stages
(``apps.pipelines.defaults.seed_new_company_boards``: the company is new, so no lock or read),
and from D2.2c-1 with the default move-form options
(``apps.deal_settings.defaults.seed_new_company_move_options``, likewise),
and from D2.2c-2 with the default deal types
(``apps.deal_settings.defaults.seed_new_company_deal_types``, likewise).
Nothing here writes ``status`` or ``access_level`` itself, so the audit log shows the
usual ``created``, ``access_level`` and ``status`` entries.

It ALWAYS makes a NEW company. It never adds an Admin to an existing one: there is no
company id parameter. The caller is a trusted internal path (the ``create_workspace``
command, registration, the later "create another workspace" endpoint), which has already
decided who the owner is.

All or nothing in one transaction; run again if PostgreSQL picks it as a deadlock
victim (unless the caller already has a transaction open). The company row is created
here, so nobody else can hold it: the company-first lock rule is kept trivially, and the
access services then lock the company before the membership as always.

Errors: ``ProvisioningError`` with a stable code: invalid_name, invalid_timezone,
owner_inactive, slug_unavailable.

Stage 10, step 6 adds ``create_additional_workspace(user, name, timezone)``, the policy layer
behind POST /api/v1/auth/me/workspaces/: the feature flag, an active account with a verified
email, and at most ``WORKSPACE_CREATION_LIMIT`` workspaces created this way per account over
its lifetime (counted on ``Company.created_by``, the only path that sets it). It locks the
account's row, counts and provisions in ONE transaction, so parallel requests by the same
account are serialized and cannot pass the limit. Registration and the operator command still
call ``provision_workspace`` directly: no ``created_by``, no limit.
"""

import secrets
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from apps.access.actors import Actor
from apps.access.services import (
    change_access_level,
    record_membership_created,
    set_membership_status,
)
from apps.common.retry import retry_on_deadlock
from apps.deal_settings.defaults import seed_new_company_deal_types, seed_new_company_move_options
from apps.pipelines.defaults import seed_new_company_boards

from .models import Company, CompanyMembership, User
from .services import ensure_default_job_roles
from .validators import has_forbidden_characters, validate_iana_timezone

SYSTEM = Actor.system()
NAME_MAX = 255
SLUG_MAX = 63
SLUG_ATTEMPTS = 20


class ProvisioningError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Workspace:
    company: Company
    membership: CompanyMembership


def clean_name(name):
    # Whitespace runs (spaces, tabs, line breaks...) collapse to one space, as before step 6; what is
    # left may not contain the characters refused in displayed names (step 6, D5): other controls,
    # lone surrogates and bidirectional overrides.
    name = " ".join((name if isinstance(name, str) else "").split())
    if not name or len(name) > NAME_MAX or has_forbidden_characters(name):
        raise ProvisioningError(
            "invalid_name",
            f"Enter a workspace name of 1 to {NAME_MAX} characters, without control characters.",
        )
    return name


def clean_timezone(value):
    value = value if isinstance(value, str) and value else "UTC"
    try:
        validate_iana_timezone(value)
    except ValidationError:
        raise ProvisioningError("invalid_timezone", "Enter a valid IANA time zone name.") from None
    return value


def slug_candidates(name):
    """base, base-2, base-3 ... then random suffixes; every one a valid company slug."""
    base = slugify(name, allow_unicode=False)[: SLUG_MAX - 7].strip("-") or "workspace"
    yield base
    for n in range(2, SLUG_ATTEMPTS):
        yield f"{base}-{n}"
    while True:
        yield f"{base}-{secrets.token_hex(3)}"


def _create_company(name, timezone, created_by):
    for index, slug in enumerate(slug_candidates(name)):
        if index >= SLUG_ATTEMPTS + 5:
            raise ProvisioningError("slug_unavailable", "Could not find a free workspace address.")
        try:
            with transaction.atomic():  # a savepoint: a taken slug must not poison the outer transaction
                return Company.objects.create(name=name, slug=slug, timezone=timezone, created_by=created_by)
        except IntegrityError:
            continue


@retry_on_deadlock
def provision_workspace(owner, name, timezone="UTC", *, created_by=None):
    """
    A new company with ``owner`` as its first, active Admin. Returns a Workspace.

    ``created_by`` is given only by ``create_additional_workspace`` (always the owner); it is
    what the self-service limit counts. Every other caller leaves it NULL.
    """
    if created_by is not None and created_by.pk != owner.pk:
        raise ValueError("created_by must be the owner")
    name, timezone = clean_name(name), clean_timezone(timezone)
    with transaction.atomic():
        if not type(owner).objects.filter(pk=owner.pk, is_active=True).exists():
            raise ProvisioningError("owner_inactive", "The workspace owner is not an active account.")
        company = _create_company(name, timezone, created_by)
        ensure_default_job_roles(company)  # the seven defaults; assigned to nobody
        seed_new_company_boards(company)  # Stage L1a: the default boards and stages (new company: no lock or read)
        seed_new_company_move_options(company)  # D2.2c-1: the default move-form options (likewise)
        seed_new_company_deal_types(company)  # D2.2c-2: the default deal types (likewise)
        membership = CompanyMembership(company=company, user=owner)  # pending, User (defaults)
        membership.save()
        record_membership_created(SYSTEM, membership)
        change_access_level(SYSTEM, membership, CompanyMembership.AccessLevel.ADMIN)
        set_membership_status(SYSTEM, membership, CompanyMembership.Status.ACTIVE)
        membership = CompanyMembership.objects.get(pk=membership.pk)
    return Workspace(company=company, membership=membership)


# --- self-service: another workspace for a signed-in account (Stage 10, step 6) ---------------


def created_workspace_count(user):
    """Workspaces this account created through the self-service endpoint, ever.

    Counted on ``created_by`` alone: not on the company's status, nor on the account's current
    membership, access level or removal. NULL (registration, operator, older) never matches.
    """
    return Company.objects.filter(created_by_id=user.pk).count()


@retry_on_deadlock
def create_additional_workspace(user, name, timezone="UTC"):
    """
    A new workspace with ``user`` as its active Admin and recorded creator, or ProvisioningError:
    workspace_creation_disabled, invalid_name, invalid_timezone, account_inactive,
    email_not_verified, workspace_limit_reached, slug_unavailable.

    Lock order: the account's row (FOR NO KEY UPDATE, holding nothing else), then only rows this
    transaction creates (the company, then the access services' company-then-membership locks).
    The lock serializes creations by one account: a second request waits for it, then counts
    again and sees the first one's company. It does not conflict with the KEY SHARE lock that
    other transactions take when they insert rows pointing at this account (an invitation
    acceptance adding a membership), so those never wait for it. This is the outermost
    transaction, so a deadlock retry reruns all of it: lock, checks, count, creation.
    """
    if not settings.WORKSPACE_CREATION_ENABLED:
        raise ProvisioningError("workspace_creation_disabled", "Creating workspaces is not available.")
    name, timezone = clean_name(name), clean_timezone(timezone)
    with transaction.atomic():
        locked = User.objects.select_for_update(no_key=True).filter(pk=user.pk, is_active=True).first()
        if locked is None:
            raise ProvisioningError("account_inactive", "This account is not active.")
        if locked.email_verified_at is None:
            raise ProvisioningError(
                "email_not_verified", "Verify your email address before creating a workspace."
            )
        limit = settings.WORKSPACE_CREATION_LIMIT
        if created_workspace_count(locked) >= limit:
            raise ProvisioningError(
                "workspace_limit_reached", f"An account can create at most {limit} workspaces."
            )
        return provision_workspace(locked, name, timezone, created_by=locked)
