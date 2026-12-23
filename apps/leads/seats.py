"""
Stage L1a: who may put whom in a lead's seat. THE ONE PLACE for seat-assignment policy.

Seat assignment is deliberately separate from ordinary lead editing: ``leads.edit`` alone is NOT
assumed to be LEO's rule. The data model (``LeadSeat``) and the APIs call ``authorize`` and never
decide themselves, so the policy can change after LEO verification without touching either.

L1a supports one case, the LEO New Lead form's optional "Assign to" (spec-confirmed field):

  * Only the Sales seat can be filled at creation (the form offers one assignee, and LEO's Lead
    Distribution "assigns the owning Sales rep on new leads").
  * The actor needs ``leads.create`` (checked by the view) and nothing more. Whether LEO limits
    who may pick another person is NOT verified.

The seat holder must be an ACTIVE membership of an active account in the same company and must
not be Read Only (inferred: LEO's booking "skips ... Read Only users" and Read Only members
cannot change leads; NOT verified). Seat changes after creation (claim, reassign, clear) come with
L1b and distribution and will extend ``authorize``.
"""

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.accounts.models import CompanyMembership

from . import constants as c

AT_CREATION = "create"
CREATION_ROLES = frozenset({c.SALES})


def seat_holder(company_id, membership_id):
    """The membership that may hold a seat, or ``seat_holder_not_found`` / ``seat_holder_read_only``."""
    holder = (
        CompanyMembership.objects.filter(
            pk=membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).first()
    )
    if holder is None:
        raise AccessValidationError("seat_holder_not_found", "No such member to assign.")
    if holder.access_level == CompanyMembership.AccessLevel.READ_ONLY:
        raise AccessValidationError("seat_holder_read_only", "A Read Only member cannot hold a seat.")
    return holder


def authorize(actor_membership, effective, *, role, context, lead=None):
    """Refuse (AccessDenied / AccessValidationError) a seat change the policy does not allow."""
    if role not in c.SEAT_ROLE_VALUES:
        raise AccessValidationError("invalid_seat_role", "Unknown seat.")
    if context == AT_CREATION:
        if role not in CREATION_ROLES:
            raise AccessValidationError("invalid_seat_role", "Only the Sales seat can be set when creating a lead.")
        return
    raise AccessDenied("not_authorized", "Changing seats is not available yet.")
