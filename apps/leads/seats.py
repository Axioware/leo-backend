"""
Stages L1a and L1b-2: who may put whom in a lead's seat. THE ONE PLACE for seat-assignment policy.

Seat assignment is deliberately separate from ordinary lead editing: ``leads.edit`` alone is NOT
assumed to be LEO's rule. The data model (``LeadSeat``) and the services call ``authorize`` /
``reauthorize`` and never decide themselves, so the policy can change after LEO verification
without touching either.

Contexts:

  * ``AT_CREATION`` (L1a): the New Lead form's optional "Assign to" (Spec: that field exists).
    Only the Sales seat can be filled (the form offers one assignee, and LEO's Lead Distribution
    "assigns the owning Sales rep on new leads"). The actor needs ``leads.create`` (checked by the
    view) and nothing more. Whether LEO limits who may pick another person is NOT verified.
  * ``ASSIGN`` / ``CLEAR`` (L1b-2): assigning, replacing or clearing any of the five seats after
    creation. Approved provisional policy: **Admins only** (Decision). LEO evidence is thin: Spec
    "Unclaimed seats can be claimed. Reassigning asks who keeps each report credit"; bulk "assign
    seat … (admins and managers for some)"; Automations have an "API Assign permission". Claiming,
    the report-credit choice and distribution are not implemented here.

Seat holder (Inferred, not verified): an ACTIVE membership of an active account in the same
company, not Read Only (LEO's booking "skips ... Read Only users" and Read Only members cannot
change leads).

Locks (L1b-2; the caller already holds the lead row lock): ``reauthorize`` takes the company row
``FOR SHARE`` and re-reads the actor; ``seat_holder(lock=True)`` takes the holder's membership row
``FOR SHARE``. Every access change and member removal locks the company row first (``FOR NO KEY
UPDATE``) and then membership rows, and none of them locks a lead, so the global order is
lead -> company -> memberships and no cycle is possible. While a seat change holds these shared
locks, the holder cannot be removed and the actor cannot be demoted; a removal that committed
first makes the holder invalid (``seat_holder_not_found``).
"""

from django.db import connection

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.accounts.models import Company, CompanyMembership

from . import constants as c

AT_CREATION, ASSIGN, CLEAR = "create", "assign", "clear"
CREATION_ROLES = frozenset({c.SALES})
ADMIN = CompanyMembership.AccessLevel.ADMIN


def _share_lock(model, pk):
    """``SELECT … FOR SHARE`` on one row (PostgreSQL; SQLite has no row locks)."""
    if connection.vendor != "postgresql":
        return
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT 1 FROM {table} WHERE id = %s FOR SHARE", [pk])


def seat_holder(company_id, membership_id, *, lock=False):
    """
    The membership that may hold a seat, or ``seat_holder_not_found`` / ``seat_holder_read_only``.
    ``lock=True`` (inside a transaction) holds its row ``FOR SHARE`` before reading it.
    """
    if lock:
        _share_lock(CompanyMembership, membership_id)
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


def _check_role(role, context):
    if role not in c.SEAT_ROLE_VALUES:
        raise AccessValidationError("invalid_seat_role", "Unknown seat.")
    if context == AT_CREATION and role not in CREATION_ROLES:
        raise AccessValidationError("invalid_seat_role", "Only the Sales seat can be set when creating a lead.")


def _may_change(access_level):
    """The ASSIGN / CLEAR rule. Change THIS to change who may assign seats."""
    return access_level == ADMIN


def authorize(actor_membership, effective, *, role, context, lead=None):
    """Refuse (AccessDenied / AccessValidationError) a seat change the policy does not allow."""
    _check_role(role, context)
    if context == AT_CREATION:
        return
    if context in (ASSIGN, CLEAR) and _may_change(effective.access_level):
        return
    raise AccessDenied("not_authorized", "Only an Admin can change a lead's seats.")


def reauthorize(company_id, actor_membership_id, *, role, context):
    """
    Under the lead lock: lock the company row FOR SHARE, then re-read the acting membership and
    apply the rule again, so a concurrent demotion, removal or account deactivation is honoured.
    """
    _share_lock(Company, company_id)
    actor = (
        CompanyMembership.objects.filter(
            pk=actor_membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).values_list("access_level", flat=True).first()
    )
    if actor is None or not _may_change(actor):
        raise AccessDenied("not_authorized", "Only an Admin can change a lead's seats.")
