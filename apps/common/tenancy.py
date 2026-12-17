"""
Tenant resolution: from an authenticated user and a requested company id to the
CompanyMembership that is the authorization principal for company-owned work.

The global User only proves *who is calling*. Everything inside a company is
decided from the membership returned here. Used by the DRF layer, services and
Celery tasks alike; nothing here depends on a request.
"""

from dataclasses import dataclass

from django.core.exceptions import ValidationError

from apps.accounts.models import Company, CompanyMembership


class TenantError(Exception):
    """Base class for tenant resolution failures."""


class TenantNotFound(TenantError):
    """
    No usable membership: the company does not exist, or the user is not an
    ACTIVE member of it (non-member, pending, removed, or inactive user). All
    of these look identical to the caller (HTTP 404) so the existence of a
    company is not revealed to outsiders.
    """


class CompanySuspended(TenantError):
    """An active member's company is suspended (HTTP 403)."""


@dataclass(frozen=True)
class TenantContext:
    company: Company
    membership: CompanyMembership

    @property
    def company_id(self):
        return self.company.pk


def resolve_tenant(user, company_id):
    """
    Return the TenantContext for ``user`` in ``company_id``.

    Order matters: membership is checked first, so someone who is not an
    active member learns nothing about the company (not even that it is
    suspended).
    """
    if user is None or not getattr(user, "is_authenticated", False):
        raise TenantNotFound
    if not getattr(user, "is_active", False):
        raise TenantNotFound
    try:
        membership = (
            CompanyMembership.objects.select_related("company")
            .filter(
                user_id=user.pk,
                company_id=company_id,
                status=CompanyMembership.Status.ACTIVE,
            )
            .first()
        )
    except (ValueError, TypeError, ValidationError):
        # Malformed company id (not a UUID).
        raise TenantNotFound from None
    if membership is None:
        raise TenantNotFound
    if membership.company.status == Company.Status.SUSPENDED:
        raise CompanySuspended
    return TenantContext(company=membership.company, membership=membership)
