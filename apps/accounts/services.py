"""
Job-role assignment service, the default job roles of a company (Stage 11.0), and
(Stage 10, step 5, at the end of this module) the signed-in person's own profile
update and workspace list.

ALL changes to which job roles a membership holds must go through one of the two
supported paths in this module:

  * ``assign_job_role()`` / ``unassign_job_role()``: no actor (the Django admin's
    membership inline, invitation acceptance); not audited;
  * ``assign_member_job_role()`` / ``unassign_member_job_role()`` (Stage 11.1): an
    acting member or operator, authorized with the access rules; each real change
    writes one ``MembershipJobRoleChangeLog`` row.

Both lock the company row first, then the membership, then the job role, and both
write through ``MembershipJobRole.save()`` / ``delete()``, so the model rules below
apply to either path.

Why not ``membership.job_roles.add() / remove() / set() / clear()``?
Django's many-to-many manager works on the through table with bulk SQL: it
does not call ``MembershipJobRole.save()`` or ``clean()``, does not lock
anything, and decides "already assigned?" from a snapshot, so two concurrent
callers can race. ``MembershipJobRole`` and its queryset reject the obvious
violations as a safety net, but only this module checks the rules and
serialises writers under a transaction. Direct ``MembershipJobRole.objects
.create()`` and ``bulk_create()`` likewise are not the supported path.

All four functions are run again from the start if PostgreSQL picks their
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

from .models import Company, CompanyMembership, JobRole, MembershipJobRole, MembershipJobRoleChangeLog, User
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


# --- job roles of another member, through the company API (Stage 11.1) -------------------------
#
# ``assign_member_job_role`` / ``unassign_member_job_role`` are what the company API calls. They
# add an ACTOR to the two functions above and authorize it with the access services' own code
# (``apps.access.services.open_member_change``), so the rules are the access rules, not a copy:
#
#   * nobody changes their own job roles, Admins included (``cannot_edit_self``);
#   * an Admin, or a member holding team.manage_access, changes other members' job roles;
#   * only an Admin changes an Admin's job roles (``only_admin_manages_admin``);
#   * Read Only members and members without team.manage_access cannot (``not_authorized``);
#     a job role (Manager included) changes nothing: job roles never grant anything.
#
# Lock order: company row (FOR NO KEY UPDATE), target membership, acting membership (all in
# ``open_member_change``, exactly as an access change), then the job role row. Every
# company-scoped writer takes the company row first, so this cannot deadlock with access,
# status, Teams, invitation or default-role changes of the same company.
#
# Only ACTIVE memberships of ACTIVE accounts are targets (the members list's people); anything
# else, or another company's membership, is ``member_not_found``. A job role of another company
# or an unknown id is ``job_role_not_found``. A deactivated role cannot be given
# (``job_role_inactive``) but can still be taken away. Every real change writes one
# MembershipJobRoleChangeLog row in the same transaction; a no-op writes nothing.


def _target_is_member(membership):
    return membership.status == CompanyMembership.Status.ACTIVE and User.objects.filter(
        pk=membership.user_id, is_active=True
    ).exists()


def _open_job_role_change(actor, company_id, membership_id, job_role_id):
    """Lock, authorize and re-check. Returns (MemberChange, locked JobRole). Call inside atomic()."""
    from apps.access.exceptions import AccessValidationError
    from apps.access.services import open_member_change

    # Before any lock, so an id that is not a member here is answered alike for everybody.
    target = CompanyMembership.objects.filter(pk=membership_id, company_id=company_id).first()
    if target is None or not _target_is_member(target):
        raise AccessValidationError("member_not_found", "No such member.")
    change = open_member_change(actor, target)
    # Again under the company lock: a removal may have committed while we waited for it.
    if not _target_is_member(change.target):
        raise AccessValidationError("member_not_found", "No such member.")
    role = JobRole.objects.select_for_update().filter(pk=job_role_id, company_id=company_id).first()
    if role is None:
        raise AccessValidationError("job_role_not_found", "No such job role.")
    return change, role


def _log_job_role_change(change, role, kind):
    MembershipJobRoleChangeLog.objects.create(
        company_id=change.target.company_id, target=change.target, job_role=role, kind=kind,
        actor=change.actor, operator=change.operator, source=change.source,
    )


@retry_on_deadlock
def assign_member_job_role(actor, company_id, membership_id, job_role_id):
    """
    Give one job role to one other member of the company. Returns ``(target, created)``;
    ``created`` is False when the member already held it (nothing written, nothing logged).
    Raises AccessDenied (403) or AccessValidationError: member_not_found, job_role_not_found,
    job_role_inactive.
    """
    from apps.access.exceptions import AccessValidationError

    with transaction.atomic():
        change, role = _open_job_role_change(actor, company_id, membership_id, job_role_id)
        if _get_assignment(change.target, role) is not None:
            return change.target, False
        if not role.is_active:
            raise AccessValidationError("job_role_inactive", "This job role is deactivated.")
        try:
            with transaction.atomic():  # savepoint: the unique constraint is the backstop
                MembershipJobRole(membership=change.target, job_role=role).save()
        except IntegrityError:
            if _get_assignment(change.target, role) is None:
                raise
            return change.target, False
        _log_job_role_change(change, role, MembershipJobRoleChangeLog.Kind.ASSIGNED)
        return change.target, True


@retry_on_deadlock
def unassign_member_job_role(actor, company_id, membership_id, job_role_id):
    """
    Take one job role away from one other member (also a deactivated role). Returns the target.
    Raises AccessDenied (403) or AccessValidationError: member_not_found, job_role_not_found,
    job_role_not_assigned.
    """
    from apps.access.exceptions import AccessValidationError

    with transaction.atomic():
        change, role = _open_job_role_change(actor, company_id, membership_id, job_role_id)
        assignment = _get_assignment(change.target, role)
        if assignment is None:
            raise AccessValidationError("job_role_not_assigned", "The member does not have this job role.")
        assignment.delete()
        _log_job_role_change(change, role, MembershipJobRoleChangeLog.Kind.UNASSIGNED)
        return change.target


def company_job_roles(company_id, *, include_inactive=False):
    """The company's job roles by name; active ones only unless ``include_inactive``."""
    roles = JobRole.objects.filter(company_id=company_id).order_by("name", "pk")
    return roles if include_inactive else roles.filter(is_active=True)


# --- the default job roles a company starts with (Stage 11.0) ---------------------------------
#
# ``ensure_default_job_roles`` is the one place that creates ``JobRole.DEFAULT_ROLES``: called by
# ``provision_workspace`` (registration, the create_workspace command, self-service workspaces),
# by the Django admin when a company is added there, and by the ``seed_default_job_roles``
# backfill command. It only ever ADDS a missing default role. It never renames, reactivates or
# deletes a role, never touches custom roles and never assigns a role to anybody.
#
# A default role is missing when neither its slug nor its name (ignoring case, as the database's
# unique constraint does) is used by any role of the company, active or not:
#
#   present        a role with the slug exists and is active (its name may have been edited)
#   inactive       a role with the slug exists but was deactivated: left deactivated
#   name_conflict  the slug is free but another role already has the name: left alone
#   missing        neither: created (reported as ``created``), or ``would create`` in a plan

DEFAULT_ROLE_PRESENT = "present"
DEFAULT_ROLE_INACTIVE = "inactive"
DEFAULT_ROLE_NAME_CONFLICT = "name_conflict"
DEFAULT_ROLE_MISSING = "missing"
DEFAULT_ROLE_CREATED = "created"


def _default_role_state(company_id):
    """{slug: (state, pk of the role holding the slug or None)} for the seven defaults. One query."""
    by_slug, names = {}, set()
    for pk, slug, lowered, active in JobRole.objects.filter(company_id=company_id).annotate(
        lowered=Lower("name")
    ).values_list("pk", "slug", "lowered", "is_active"):
        by_slug[slug] = (pk, active)
        names.add(lowered)
    state = {}
    for slug, name in JobRole.DEFAULT_ROLES:
        if slug in by_slug:
            pk, active = by_slug[slug]
            state[slug] = (DEFAULT_ROLE_PRESENT if active else DEFAULT_ROLE_INACTIVE, pk)
        elif name.lower() in names:
            state[slug] = (DEFAULT_ROLE_NAME_CONFLICT, None)
        else:
            state[slug] = (DEFAULT_ROLE_MISSING, None)
    return state


def plan_default_job_roles(company):
    """What ``ensure_default_job_roles`` would do, as {slug: state}. Reads only, locks nothing."""
    return {slug: s for slug, (s, _) in _default_role_state(getattr(company, "pk", company)).items()}


@retry_on_deadlock
def ensure_default_job_roles(company):
    """
    Create the default job roles the company is missing. Returns {slug: state}, in
    ``JobRole.DEFAULT_ROLES`` order, where a role made by this call is ``created``.

    Idempotent. Locks the company row FIRST (FOR NO KEY UPDATE, as the job-role and access
    services do), so two callers for one company run one after the other and the second finds
    everything present. A writer that takes no company lock (the Django admin's job-role form)
    can still insert the same slug or name meanwhile: the insert skips conflicting rows
    (ON CONFLICT DO NOTHING on either unique constraint, no error, no savepoint needed) and
    the re-read reports the role by what is actually stored. Runs inside the caller's
    transaction when there is one (provisioning, the Django admin), else in its own, retried
    as a whole if PostgreSQL picks it as a deadlock victim.
    """
    company_id = getattr(company, "pk", company)
    # No savepoint: nothing here recovers from an error, so any failure rolls back the caller's
    # whole transaction (a half-provisioned company must not survive).
    with transaction.atomic(savepoint=False):
        Company.objects.select_for_update(no_key=True).get(pk=company_id)
        before = _default_role_state(company_id)
        new = {
            slug: JobRole(company_id=company_id, slug=slug, name=name)
            for slug, name in JobRole.DEFAULT_ROLES
            if before[slug][0] == DEFAULT_ROLE_MISSING
        }
        if not new:
            return {slug: s for slug, (s, _) in before.items()}
        JobRole.objects.bulk_create(new.values(), ignore_conflicts=True)
        after = _default_role_state(company_id)
        return {
            slug: DEFAULT_ROLE_CREATED if slug in new and pk == new[slug].pk else s
            for slug, (s, pk) in after.items()
        }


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


def active_member(company_id, membership_id):
    """
    One member of the company as the members list would show them (ACTIVE membership, ACTIVE
    account), or None: pending, removed, disabled, unknown and another company's memberships all
    look alike. No job roles loaded (Stage 11.2 access card).
    """
    return (
        CompanyMembership.objects.filter(
            pk=membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        )
        .first()
    )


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
