"""
Job-role assignment service.

ALL changes to which job roles a membership holds must go through
``assign_job_role()`` and ``unassign_job_role()``.

Why not ``membership.job_roles.add() / remove() / set() / clear()``?
Django's many-to-many manager works on the through table with bulk SQL: it
does not call ``MembershipJobRole.save()`` or ``clean()``, does not lock
anything, and decides "already assigned?" from a snapshot, so two concurrent
callers can race. ``MembershipJobRole`` and its queryset reject the obvious
violations as a safety net, but only this module checks the rules and
serialises writers under a transaction. Direct ``MembershipJobRole.objects
.create()`` and ``bulk_create()`` likewise are not the supported path.

Both functions are run again from the start if PostgreSQL picks their
transaction as a deadlock victim (``apps.common.retry``), unless the caller
already has a transaction open.

Rules enforced here:
  * membership and job role belong to the same company
    (also enforced by the composite foreign keys in the database),
  * no new assignment on a removed membership,
  * no new assignment of an inactive job role,
  * assigning an already-assigned role is a no-op (idempotent),
  * no unassignment from a removed membership (its assignments are history).

Existing assignments are never touched when a role is deactivated or a
membership is removed or reactivated.
"""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.common.retry import retry_on_deadlock

from .models import Company, CompanyMembership, JobRole, MembershipJobRole


def _lock(membership, job_role):
    """
    Lock company, then membership, then job role, and re-read the rows, so the
    checks below use current data and a concurrent removal/deactivation cannot
    slip in between check and write.

    The company comes FIRST, as in ``apps.access.services``: writing an
    assignment checks its company foreign key at commit, so taking the
    membership first deadlocks with an access or status change. Call inside
    atomic().
    """
    company_id = CompanyMembership.objects.values_list("company_id", flat=True).get(
        pk=membership.pk
    )
    Company.objects.select_for_update(no_key=True).get(pk=company_id)
    membership = CompanyMembership.objects.select_for_update().get(pk=membership.pk)
    if job_role is not None:
        job_role = JobRole.objects.select_for_update().get(pk=job_role.pk)
    return membership, job_role


def _get_assignment(membership, job_role):
    return MembershipJobRole.objects.filter(
        membership=membership, job_role=job_role
    ).first()


@retry_on_deadlock
def assign_job_role(membership, job_role):
    """
    Give ``job_role`` to ``membership``.

    Returns ``(assignment, created)``. ``created`` is False when the role was
    already assigned (the call is idempotent, also under concurrency).
    Raises ValidationError with code ``cross_company_job_role``,
    ``membership_removed`` or ``job_role_inactive``.
    """
    with transaction.atomic():
        membership, job_role = _lock(membership, job_role)

        existing = _get_assignment(membership, job_role)
        if existing is not None:
            # Already held: nothing to add, so status changes do not matter.
            return existing, False

        assignment = MembershipJobRole(membership=membership, job_role=job_role)
        try:
            # save() runs the model rules (company, removed, inactive).
            with transaction.atomic():  # savepoint around the INSERT
                assignment.save()
        except IntegrityError:
            # Backstop: the unique constraint won a race the lock did not
            # cover (e.g. a writer outside this service).
            existing = _get_assignment(membership, job_role)
            if existing is None:
                raise
            return existing, False
        return assignment, True


@retry_on_deadlock
def unassign_job_role(membership, job_role):
    """
    Remove ``job_role`` from ``membership``. Returns True if an assignment was
    deleted, False if there was none.

    Raises ValidationError (code ``membership_removed``) for a removed
    membership: its assignments are history. Deactivated roles can still be
    unassigned.
    """
    with transaction.atomic():
        membership, job_role = _lock(membership, job_role)
        if membership.status == CompanyMembership.Status.REMOVED:
            raise ValidationError(
                "Job roles cannot be unassigned from a removed membership; its "
                "assignments are kept as history.",
                code="membership_removed",
            )
        assignment = _get_assignment(membership, job_role)
        if assignment is None:
            return False
        assignment.delete()
        return True
