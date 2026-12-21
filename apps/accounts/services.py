"""
Job-role assignment service, and (Stage 10, step 5, at the end of this module) the
signed-in person's own profile update and workspace list.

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

import unicodedata
from collections.abc import Mapping

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.db.models.functions import Lower

from apps.common.retry import retry_on_deadlock

from .models import Company, CompanyMembership, JobRole, MembershipJobRole, User
from .validators import has_forbidden_characters, validate_phone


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


# --- the signed-in person's own profile and workspaces (Stage 10, step 5) ------------------------
#
# ``update_profile`` is the only write path of the profile API (PATCH /api/v1/auth/me/). It changes
# first name, last name and phone with ONE conditional UPDATE of exactly those columns:
#
#     UPDATE accounts_user SET <the named columns> WHERE id = <the user> AND is_active
#
# so it never writes the password, the credentials version, the verification date or the active
# flag, whatever the caller's instance holds. (A full ``save()`` of the request's user would write
# back the ``is_active`` loaded when the request began, re-activating an account deactivated
# meanwhile.) No explicit lock, and none held while waiting: the UPDATE waits behind a password
# reset or change that holds the user row, then PostgreSQL re-checks ``is_active`` on the committed
# row. No credentials-version bump: a profile edit keeps every session.
#
# Rules (our choices; LEO's are not documented): names are NFC-normalised and trimmed, at most 150
# characters, without control characters, line breaks or bidirectional overrides; the first name is
# required, the last name can be cleared; the phone follows ``validators.validate_phone`` and is
# stored as entered (only surrounding spaces removed); an empty phone clears it. The login email is
# not changed here (a later Account Security step).

PROFILE_FIELDS = ("first_name", "last_name", "phone")
NAME_MAX_LENGTH = 150  # User.first_name / last_name
PHONE_MAX_LENGTH = 32  # User.phone
# Never inside a name: invisible bidirectional embeddings, overrides and isolates reorder what is
# displayed around them (a name could pose as another in member lists).
class ProfileError(Exception):
    """A refused profile update: a stable ``code``; ``fields`` names the offending fields."""

    def __init__(self, code, message, fields=()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fields = tuple(fields)


def _clean_person_name(value, field, *, required):
    label = field.replace("_", " ")
    size = f"1 to {NAME_MAX_LENGTH}" if required else f"at most {NAME_MAX_LENGTH}"
    error = ProfileError(
        f"invalid_{field}",
        f"Enter a {label} of {size} characters, without control characters or line breaks.",
        fields=(field,),
    )
    if not isinstance(value, str):
        raise error
    value = unicodedata.normalize("NFC", value).strip()
    if (required and not value) or len(value) > NAME_MAX_LENGTH:
        raise error
    if has_forbidden_characters(value):
        raise error
    return value


def clean_person_name(value, field, *, required):
    """The profile's name rule, for other account-creating flows (e.g. invitation acceptance)."""
    return _clean_person_name(value, field, required=required)


def _clean_phone(value):
    if isinstance(value, str):
        value = value.strip()
        try:
            validate_phone(value)
        except ValidationError as exc:
            raise ProfileError("invalid_phone", exc.messages[0], fields=("phone",)) from None
        if len(value) <= PHONE_MAX_LENGTH:
            return value
    raise ProfileError(
        "invalid_phone",
        f"Enter a phone number of at most {PHONE_MAX_LENGTH} characters, with 7 to 15 digits, using "
        "only digits, spaces and + ( ) - . characters.",
        fields=("phone",),
    )


def _named(keys, limit=20, width=64):
    """Offending keys, as echoed back to the client: sorted, bounded in number and length."""
    return [str(key)[:width] for key in sorted(keys, key=str)[:limit]]


def update_profile(user, changes):
    """
    Change the signed-in person's first name, last name and/or phone. ``changes`` is the request
    body (field -> value); only the fields present change. Returns ``user`` with the new values.

    Errors (``ProfileError.code``): invalid_request (not a JSON object), email_change_not_supported,
    unknown_field (any other key, such as password, is_active, is_staff or credentials_version),
    empty_update, invalid_first_name, invalid_last_name, invalid_phone, account_inactive (the
    account was deactivated or deleted, even a moment ago: nothing is written).
    """
    if not isinstance(changes, Mapping):
        raise ProfileError("invalid_request", "Send a JSON object with the fields to change.")
    if "email" in changes:
        raise ProfileError(
            "email_change_not_supported", "The login email cannot be changed here.", fields=("email",)
        )
    unknown = set(changes) - set(PROFILE_FIELDS)
    if unknown:
        raise ProfileError(
            "unknown_field", "Only first_name, last_name and phone can be changed here.",
            fields=_named(unknown),
        )
    if not changes:
        raise ProfileError("empty_update", "Send at least one of first_name, last_name and phone.")
    cleaned = {}
    if "first_name" in changes:
        cleaned["first_name"] = _clean_person_name(changes["first_name"], "first_name", required=True)
    if "last_name" in changes:
        cleaned["last_name"] = _clean_person_name(changes["last_name"], "last_name", required=False)
    if "phone" in changes:
        cleaned["phone"] = _clean_phone(changes["phone"])
    # One statement, exactly these columns, and only while the account is active (see above).
    if not User.objects.filter(pk=user.pk, is_active=True).update(**cleaned):
        raise ProfileError("account_inactive", "This account is not active.")
    for name, value in cleaned.items():
        setattr(user, name, value)
    return user


def _active_roles():
    return JobRole.objects.filter(is_active=True).order_by("name", "id")


def active_workspaces(user):
    """
    The workspaces ``user`` can open: their ACTIVE memberships, each with its company and
    ``active_job_roles`` (active roles only, by name). Pending and removed memberships are left
    out; a suspended company is listed with its status (the tenant check still refuses to open
    it). Scoped to this user only; nothing else selects the rows. Ordered by company name
    (case-insensitive), then company id. Paginated: count, page and job roles, three queries.
    """
    if not user.is_active:
        return CompanyMembership.objects.none()
    return (
        CompanyMembership.objects.filter(user_id=user.pk, status=CompanyMembership.Status.ACTIVE)
        .select_related("company")
        .prefetch_related(Prefetch("job_roles", queryset=_active_roles(), to_attr="active_job_roles"))
        .order_by(Lower("company__name"), "company_id")
    )


def active_job_roles(membership):
    """The membership's active job roles, by name (the same rule as ``active_workspaces``)."""
    return list(_active_roles().filter(company_id=membership.company_id, memberships=membership))


# --- the company's members list (Stage 10, step 7) -------------------------------------------------

# The Teams order (apps.teams.services.MEMBER_ORDER), through the membership's user.
MEMBER_ORDER = ("user__first_name", "user__last_name", "user__email", "pk")


def active_members(company_id):
    """
    The people of one company as its members list shows them: ACTIVE memberships of ACTIVE
    accounts (pending, removed and disabled accounts are not members anyone works with), each
    with its active job roles of THIS company, by name, as ``active_job_roles``. One query for
    the page plus one for the roles, whatever the page size.
    """
    roles = _active_roles().filter(company_id=company_id)
    return (
        CompanyMembership.objects.filter(
            company_id=company_id, status=CompanyMembership.Status.ACTIVE, user__is_active=True
        )
        .select_related("user")
        .prefetch_related(Prefetch("job_roles", queryset=roles, to_attr="active_job_roles"))
        .order_by(*MEMBER_ORDER)
    )
