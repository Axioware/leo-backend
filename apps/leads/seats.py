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

  * ``HANDOFF`` (D2.2c-3 H2, [OWNER] approved): filling the Dispo seat (``operations``) and the TC
    seat (``tc``) AS PART OF THE UNDER CONTRACT HAND-OFF, and nothing else. The actor needs
    ``leads.edit``; Admin access is not required. No other seat, no clearing and no ordinary seat
    endpoint uses this context: ``editing.assign_seat`` / ``clear_seat`` always pass ``ASSIGN`` /
    ``CLEAR``, which stay Admin-only. The hand-off transaction (H3) is the only intended caller.
    The holder must also have the seat's ACTIVE job role (``HANDOFF_JOB_ROLES``): Operations for
    Dispo, TC for TC.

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

HAND-OFF errors (internal identifiers for H3; all ``AccessValidationError`` unless noted):

  * ``not_authorized`` (``AccessDenied``): the actor lacks ``leads.edit`` (or lost it meanwhile);
  * ``invalid_seat_role``: a seat other than ``operations`` / ``tc`` was asked for;
  * ``seat_holder_not_found``: not an active member of this company with an active account (same
    code as ordinary assignment; another company's member is answered alike);
  * ``seat_holder_read_only``: a Read Only member (same code as ordinary assignment);
  * ``seat_holder_ineligible`` (new): an eligible member who lacks the seat's active job role.
    ``SeatHolderIneligible`` carries ``role`` and ``required_job_role`` (``operations`` for Dispo,
    ``tc`` for TC), so H3 can report the right field.

``handoff_holders`` checks several seats at once and returns every problem keyed by seat role
(``{role: code}``, the shape ``move_gates.MoveFormInvalid`` takes), so H3 can report all field
errors together. Job-role eligibility reads ``MembershipJobRole`` joined to an ACTIVE ``JobRole``
of the same company. Every job-role writer locks the company row ``FOR NO KEY UPDATE`` first
(``apps.accounts.services``), so a hand-off that holds the company row ``FOR SHARE`` (the gated
move's step 2) sees eligibility that cannot change before it commits.
"""

from django.db import connection

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access import resolver
from apps.accounts.models import Company, CompanyMembership, MembershipJobRole

from . import constants as c

AT_CREATION, ASSIGN, CLEAR, HANDOFF = "create", "assign", "clear", "handoff"
CREATION_ROLES = frozenset({c.SALES})
ADMIN = CompanyMembership.AccessLevel.ADMIN

# D2.2c-3 H2 [OWNER]: the seats the hand-off may fill, and the job-role slug each holder must hold
# (Dispo = the operations seat; TC = the tc seat). Nothing else is fillable in a hand-off.
HANDOFF_JOB_ROLES = {c.OPERATIONS: "operations", c.TC: "tc"}
HANDOFF_PERMISSION = "leads.edit"
_HANDOFF_SEAT_NAMES = {c.OPERATIONS: "Dispo", c.TC: "TC"}
_HANDOFF_JOB_ROLE_NAMES = {"operations": "Operations", "tc": "TC"}
HANDOFF_DENIED = "You cannot hand this lead off."


class SeatHolderIneligible(AccessValidationError):
    """D2.2c-3 H2: the member may hold a seat but lacks the seat's active job role."""

    def __init__(self, role):
        self.role = role
        self.required_job_role = HANDOFF_JOB_ROLES[role]
        super().__init__(
            "seat_holder_ineligible",
            f"The {_HANDOFF_SEAT_NAMES[role]} seat needs a member with the "
            f"{_HANDOFF_JOB_ROLE_NAMES[self.required_job_role]} job role.",
        )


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
    if context == HANDOFF and role not in HANDOFF_JOB_ROLES:
        raise AccessValidationError("invalid_seat_role", "Only the Dispo and TC seats can be set in a hand-off.")


def _may_change(access_level):
    """The ASSIGN / CLEAR rule. Change THIS to change who may assign seats."""
    return access_level == ADMIN


def authorize(actor_membership, effective, *, role, context, lead=None):
    """Refuse (AccessDenied / AccessValidationError) a seat change the policy does not allow."""
    _check_role(role, context)
    if context == AT_CREATION:
        return
    if context == HANDOFF:
        if effective is not None and effective.allows(HANDOFF_PERMISSION):
            return
        raise AccessDenied("not_authorized", HANDOFF_DENIED)
    if context in (ASSIGN, CLEAR) and _may_change(effective.access_level):
        return
    raise AccessDenied("not_authorized", "Only an Admin can change a lead's seats.")


def reauthorize(company_id, actor_membership_id, *, role, context):
    """
    Under the lead lock: lock the company row FOR SHARE, then re-read the acting membership and
    apply the rule again, so a concurrent demotion, removal or account deactivation is honoured.
    """
    _share_lock(Company, company_id)
    if context == HANDOFF:
        _check_role(role, context)
        membership = CompanyMembership.objects.filter(
            pk=actor_membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).first() if actor_membership_id is not None else None
        fresh = resolver.get_effective(membership) if membership is not None else None
        if fresh is None or not fresh.allows(HANDOFF_PERMISSION):
            raise AccessDenied("not_authorized", HANDOFF_DENIED)
        return
    actor = (
        CompanyMembership.objects.filter(
            pk=actor_membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).values_list("access_level", flat=True).first()
    )
    if actor is None or not _may_change(actor):
        raise AccessDenied("not_authorized", "Only an Admin can change a lead's seats.")


# --- D2.2c-3 H2: hand-off holders (read-only; H3 writes the seats) ----------------------------


def _has_active_job_role(holder, slug):
    return MembershipJobRole.objects.filter(
        membership=holder, company_id=holder.company_id,
        job_role__company_id=holder.company_id, job_role__slug=slug, job_role__is_active=True,
    ).exists()


def handoff_holder(company_id, role, membership_id, *, lock=False):
    """
    The membership that may hold ``role`` (``operations`` / ``tc``) through a hand-off, or one of
    ``invalid_seat_role``, ``seat_holder_not_found``, ``seat_holder_read_only``,
    ``seat_holder_ineligible`` (``SeatHolderIneligible``). Reads only; writes nothing.
    ``lock=True`` holds the membership row ``FOR SHARE`` (inside the caller's transaction).
    """
    _check_role(role, HANDOFF)
    holder = seat_holder(company_id, membership_id, lock=lock)
    if not _has_active_job_role(holder, HANDOFF_JOB_ROLES[role]):
        raise SeatHolderIneligible(role)
    return holder


def handoff_holders(company_id, assignments, *, lock=False):
    """
    Check every requested hand-off seat (``{role: membership_id}``; a None id is skipped). Returns
    ``(holders, problems)``: ``holders`` maps each valid role to its membership, ``problems`` maps
    each refused role to its error code. An unknown or non-hand-off seat raises
    ``invalid_seat_role`` at once (a programming error in the caller, not a form error).
    Reads only. Roles are checked in a fixed order, so locks are taken in a stable order.
    """
    for role in assignments:
        _check_role(role, HANDOFF)
    holders, problems = {}, {}
    for role in sorted(assignments):
        membership_id = assignments[role]
        if membership_id is None:
            continue
        try:
            holders[role] = handoff_holder(company_id, role, membership_id, lock=lock)
        except AccessValidationError as exc:
            problems[role] = exc.code
    return holders, problems
