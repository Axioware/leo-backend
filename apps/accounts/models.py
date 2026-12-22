import uuid

from django.contrib.auth.hashers import check_password as check_password_hash
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import F
from django.db.models import ProtectedError
from django.db.models.functions import Lower

from .managers import UserManager, normalize_email
from .validators import (
    validate_company_slug,
    validate_iana_timezone,
    validate_lowercase_slug,
)


class User(AbstractBaseUser, PermissionsMixin):
    """
    Global login identity.

    A user is deliberately company-agnostic. Company membership, job roles,
    teams and per-company permissions live in separate models (next phase),
    so one user can belong to several companies with different access in each.
    ``last_login`` is inherited from AbstractBaseUser.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField("email address", max_length=254, unique=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    # Set when the person proves they own the address (apps.authn): by following a verification
    # link, or by completing self-registration through its emailed link. NULL = not verified.
    # It is NOT a login requirement: invited and existing accounts sign in without it. Never set
    # by hand; ``verify_existing_accounts`` is the deliberate way to mark existing accounts.
    email_verified_at = models.DateTimeField(null=True, blank=True)
    # Ends every session of this account at once when it goes up. Access and refresh tokens
    # carry the value they were issued under (claim "cv") and stop working when it no longer
    # matches. Written ONLY as an atomic increment: by ``save()`` below whenever the password
    # really changes (API, Django admin, management commands, shell), and by
    # ``apps.authn.sessions.revoke_all_sessions``. Never assigned a value.
    credentials_version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            # unique=True above is case-sensitive and satisfies Django's
            # USERNAME_FIELD check; this enforces uniqueness ignoring case.
            models.UniqueConstraint(
                Lower("email"), name="accounts_user_email_ci_unique"
            ),
        ]

    def __str__(self):
        return self.email

    def clean(self):
        # Runs during full_clean(), which ModelForms (including the admin)
        # call before validate_unique(), so duplicate checks see the
        # normalised value. super().clean() applies Django's username
        # normalisation to the login field.
        super().clean()
        self.email = normalize_email(self.email)

    # --- password changes and the credentials version -------------------------------------
    #
    # A REAL password change (set_password, set_unusable_password, or assigning a new hash)
    # is written together with ``credentials_version = credentials_version + 1`` in ONE
    # UPDATE, so every API session ends whatever path changed the password: the API, the
    # Django admin form, ``manage.py changepassword`` or the shell. The increment is computed
    # by the database, so two concurrent changes give +2, never +1.
    #
    # STALE INSTANCES. A save that does not change the password never writes ``password``
    # or ``credentials_version`` (and a full save never writes ``email_verified_at``): a profile edit made from an instance loaded before a reset
    # cannot put back the old hash or undo the revocation. "Changed" means the hash differs
    # from the one this instance LOADED (not from the database's current value, which a
    # stale instance would always differ from).
    #
    # HASH UPGRADES (Django re-hashing the same password at login when the hasher settings
    # change) are not password changes: no increment. The upgrade is written only if the
    # stored hash is still the one that was verified, so it can never restore a password
    # that was changed meanwhile.
    #
    # QuerySet.update() / bulk_update() / raw SQL bypass all of this: an architecture test
    # forbids writing these two columns that way outside this module and apps.authn.sessions.

    MANAGED_COLUMNS = frozenset({"password", "credentials_version"})
    # Written by apps.authn only (verification, registration, reset), never by hand: a FULL save
    # leaves it out, so a stale instance cannot clear a verification recorded meanwhile. A save
    # that names it in update_fields still writes it.
    SERVER_MANAGED = frozenset({"email_verified_at"})
    _loaded_password = None  # the hash as loaded from the database (None: not loaded)
    _hash_upgrade = False

    @classmethod
    def from_db(cls, db, field_names, values, *, fetch_mode=None):
        instance = super().from_db(db, field_names, values, fetch_mode=fetch_mode)
        if "password" in instance.__dict__:
            instance._loaded_password = instance.password
        return instance

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "password" in fields:
            self._loaded_password = self.password
            self._hash_upgrade = False

    def check_password(self, raw_password):
        """Django's check, with the re-hash marked as an upgrade (see above), not a change."""

        def setter(raw):
            self.set_password(raw)
            self._password = None  # as in Django: not a password change (no password_changed signal)
            self._hash_upgrade = True
            self.save(update_fields=["password"])

        return check_password_hash(raw_password, self.password, setter)

    def _password_changed(self):
        if "password" not in self.__dict__:  # deferred and never loaded: untouched
            return False
        return self.password != self._loaded_password

    def save(self, *args, **kwargs):
        # Guarantees stored emails are normalised no matter how the instance
        # was created (manager, admin, serializers, plain User(...).save()).
        # QuerySet.update() and bulk_create() bypass save() by design.
        self.email = normalize_email(self.email)
        if self._state.adding or kwargs.get("force_insert"):
            super().save(*args, **kwargs)  # a new row: everything is written, version starts at 0
            self._loaded_password, self._hash_upgrade = self.password, False
            return
        update_fields = kwargs.pop("update_fields", None)
        if update_fields is None:  # as Django does: a full save writes the loaded (non-deferred) fields
            deferred = self.get_deferred_fields()
            fields = {f.name for f in self._meta.concrete_fields if not f.primary_key and f.attname not in deferred}
            fields -= self.SERVER_MANAGED
        else:
            fields = {self._meta.get_field(name).name for name in update_fields}
        wants_password = "password" in fields
        fields -= self.MANAGED_COLUMNS
        changed = wants_password and self._password_changed()
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        version_before = self.__dict__.get("credentials_version")
        try:
            with transaction.atomic(using=using):
                if changed and self._hash_upgrade:
                    self._write_hash_upgrade(using)
                elif changed:
                    fields |= self.MANAGED_COLUMNS
                    self.credentials_version = F("credentials_version") + 1
                if fields:
                    super().save(*args, update_fields=sorted(fields), **kwargs)
                if changed and not self._hash_upgrade:
                    self.refresh_from_db(using=using, fields=["credentials_version"])
                    self._loaded_password = self.password
        except BaseException:
            if changed and not self._hash_upgrade:
                self.credentials_version = version_before  # never leave the F() expression behind
            raise
        finally:
            self._hash_upgrade = False

    def _write_hash_upgrade(self, using):
        upgraded = type(self)._base_manager.using(using).filter(
            pk=self.pk, password=self._loaded_password
        ).update(password=self.password)
        if upgraded:
            self._loaded_password = self.password
        else:  # the password was changed meanwhile: keep the database's, never the old one
            self.refresh_from_db(using=using, fields=["password", "credentials_version"])

    def get_full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self):
        return self.first_name


class Company(models.Model):
    """
    A tenant: one real-estate business using the CRM.

    All future tenant-owned records (leads, deals, pipelines, ...) will carry a
    foreign key to Company. Companies are never deleted; use ``status``.
    """

    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    # Stable unique identifier. Lowercase is enforced by validator and by a
    # database check constraint, so plain unique=True is enough.
    slug = models.SlugField(
        max_length=63, unique=True, validators=[validate_company_slug]
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.TRIAL
    )
    timezone = models.CharField(
        max_length=64, default="UTC", validators=[validate_iana_timezone]
    )
    # Stage 10, step 6: the account that created this workspace through the self-service
    # endpoint (POST /api/v1/auth/me/workspaces/), and ONLY that. Registration, operator
    # (create_workspace) and older workspaces keep NULL, so the per-account creation limit
    # counts endpoint creations alone. Never changes after creation; not editable in forms;
    # PROTECT like every other link to an account (a creator always keeps a membership row).
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="created_workspaces",
        help_text=(
            "Account that created this workspace through self-service; NULL for registration, "
            "operator and older workspaces."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "companies"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(slug=Lower("slug")),
                name="accounts_company_slug_lowercase",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["trial", "active", "suspended"]),
                name="accounts_company_status_valid",
            ),
        ]

    def __str__(self):
        return self.name


class CompanyMembership(models.Model):
    """
    Connects a global User to a Company.

    This row is the anchor for authorization inside a company. Access level,
    job roles, teams and permission overrides will attach to it in later
    phases; none of that lives on the global User.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        PENDING = "pending", "Pending"
        REMOVED = "removed", "Removed"

    class AccessLevel(models.TextChoices):
        ADMIN = "admin", "Admin"
        USER = "user", "User"
        READ_ONLY = "read_only", "Read Only"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # PROTECT: membership history must survive. Removing someone sets
    # status=REMOVED instead of deleting rows.
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="memberships",
        # The unique (company, user) constraint below already provides an
        # index with company as its leading column.
        db_index=False,
    )
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.PROTECT,
        related_name="company_memberships",
    )
    # Default is non-granting: an access-bearing status must be set explicitly.
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    # General system access tier, independent per company membership. The
    # default is deliberately not Admin. Permission logic comes later.
    access_level = models.CharField(
        max_length=20, choices=AccessLevel.choices, default=AccessLevel.USER
    )
    # Business responsibilities (Sales, Operations, Underwriter, ...). Distinct
    # from access_level. READ with this field; WRITE only through
    # apps.accounts.services.assign_job_role()/unassign_job_role(). The M2M
    # manager (add/remove/set/clear) skips save(), validation and locking; it is
    # partly guarded (see MembershipJobRole) but is not the supported path.
    job_roles = models.ManyToManyField(
        "accounts.JobRole",
        through="accounts.MembershipJobRole",
        related_name="memberships",
        blank=True,
    )
    # When the membership first became active. NULL while pending. Set once by
    # the service layer on first activation and not overwritten when a removed
    # membership is reactivated (a history model may follow later).
    joined_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "user"],
                name="accounts_membership_company_user_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["active", "pending", "removed"]),
                name="accounts_membership_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(access_level__in=["admin", "user", "read_only"]),
                name="accounts_membership_access_level_valid",
            ),
            # Target for composite foreign keys that must prove a related row
            # belongs to the same company (see MembershipJobRole).
            models.UniqueConstraint(
                fields=["company", "id"],
                name="accounts_membership_company_id_unique",
            ),
        ]

    def __str__(self):
        return f"{self.user} @ {self.company}"


class JobRole(models.Model):
    """
    A company-specific job role (business responsibility), for example Sales,
    Operations, Underwriter, TC, VA, Manager or HR.

    Job roles drive assignment and alerts. They do not grant access: access is
    decided by CompanyMembership.access_level and, in a later phase, per-person
    permissions.
    """

    # Default role set a new company starts with, to be created by the
    # company-creation service (not by a data migration). The slug is the
    # stable identifier business logic should reference; names can be edited.
    DEFAULT_ROLES = (
        ("sales", "Sales"),
        ("operations", "Operations"),
        ("underwriter", "Underwriter"),
        ("tc", "TC"),
        ("va", "VA"),
        ("manager", "Manager"),
        ("hr", "HR"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="job_roles",
        # Every unique constraint below leads with company.
        db_index=False,
    )
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=50, validators=[validate_lowercase_slug])
    # Roles are deactivated, not deleted, so history stays intact.
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "slug"], name="accounts_jobrole_company_slug_unique"
            ),
            # No duplicate names within a company, ignoring case.
            models.UniqueConstraint(
                models.F("company"),
                Lower("name"),
                name="accounts_jobrole_company_name_ci_unique",
            ),
            models.CheckConstraint(
                condition=models.Q(slug=Lower("slug")),
                name="accounts_jobrole_slug_lowercase",
            ),
            # Target for composite foreign keys (see MembershipJobRole).
            models.UniqueConstraint(
                fields=["company", "id"], name="accounts_jobrole_company_id_unique"
            ),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        super().save(*args, **kwargs)


class MembershipJobRoleQuerySet(models.QuerySet):
    """
    Guards that also apply to Django's many-to-many manager, which calls
    ``through._default_manager`` for add()/set() (bulk_create) and for
    remove()/clear()/set() (queryset delete).
    """

    def bulk_create(self, objs, *args, **kwargs):
        # bulk_create() never calls save(); run the same rules explicitly.
        objs = list(objs)
        for obj in objs:
            obj._enforce_rules()
        return super().bulk_create(objs, *args, **kwargs)

    def delete(self):
        # Assignment history of a removed membership is kept for the record.
        if self.filter(membership__status=CompanyMembership.Status.REMOVED).exists():
            raise ProtectedError(
                "Job role assignments of a removed membership are history and "
                "cannot be deleted.",
                set(),
            )
        return super().delete()

    delete.queryset_only = True

    # An assignment row records "this membership holds this role". Re-pointing
    # it would rewrite history without any rule check.
    IMMUTABLE_FIELDS = frozenset(
        {"membership", "membership_id", "job_role", "job_role_id", "company", "company_id"}
    )

    def update(self, **kwargs):
        if self.IMMUTABLE_FIELDS & kwargs.keys():
            raise ValidationError(
                "An existing job role assignment cannot be moved to another "
                "membership or job role; unassign and assign instead.",
                code="assignment_immutable",
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        if self.IMMUTABLE_FIELDS & set(fields):
            raise ValidationError(
                "An existing job role assignment cannot be moved to another "
                "membership or job role; unassign and assign instead.",
                code="assignment_immutable",
            )
        return super().bulk_update(objs, fields, *args, **kwargs)


class MembershipJobRole(models.Model):
    """
    Assignment of a JobRole to a CompanyMembership.

    SUPPORTED WRITE PATH: use ``apps.accounts.services.assign_job_role()`` and
    ``unassign_job_role()``. They validate every rule below inside a
    transaction with row locks, which nothing else here can do.

    Django's many-to-many manager (``membership.job_roles.add() / remove() /
    set() / clear()``), direct ``MembershipJobRole.objects.create()`` and
    ``bulk_create()`` are *not* the supported path, because the manager
    bypasses model save() and model validation, takes no locks and cannot see
    concurrent changes. As defence in depth, the rules that can be checked per
    row are enforced here as well, so those calls are rejected rather than
    silently accepted (see MembershipJobRoleQuerySet and delete()). They are
    still not a substitute for the service: ``QuerySet.update()`` and raw SQL
    skip all application code.

    ``company`` is stored on the row on purpose: two composite foreign keys,
    (company_id, membership_id) -> membership and (company_id, job_role_id) ->
    job role, are added in migration 0003 with raw SQL (Django cannot declare
    composite foreign keys). PostgreSQL therefore rejects any row whose
    membership and job role belong to different companies, however the row is
    written (ORM, bulk_create, M2M add(), raw SQL).

    Rules enforced by the application only (the database cannot look at a
    parent row's mutable state without a trigger):
      * no new assignment on a removed membership,
      * no new assignment of an inactive job role,
      * assignments of a removed membership cannot be deleted.
    Existing assignments are never touched when a role is deactivated or a
    membership is removed or reactivated. An existing row's membership and job
    role cannot be changed (save(), update() and bulk_update() reject it).
    Raw SQL still can; only a database trigger would stop that.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+")
    membership = models.ForeignKey(
        CompanyMembership,
        on_delete=models.PROTECT,
        related_name="job_role_assignments",
    )
    job_role = models.ForeignKey(
        JobRole,
        on_delete=models.PROTECT,
        related_name="membership_assignments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = MembershipJobRoleQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "job_role"],
                name="accounts_membershipjobrole_unique",
            ),
        ]

    def __str__(self):
        return f"{self.membership} - {self.job_role}"

    def _enforce_rules(self):
        """Application-layer rules; the same-company rule is also in the DB."""
        if not self._state.adding and self.pk is not None:
            # Existing rows are immutable: to change a role, unassign and
            # assign through the service. Compared with the stored row, so
            # editing an in-memory instance and calling save() is rejected.
            stored = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list("membership_id", "job_role_id", "company_id")
                .first()
            )
            if stored is not None and stored != (
                self.membership_id,
                self.job_role_id,
                self.company_id,
            ):
                raise ValidationError(
                    "An existing job role assignment cannot be moved to another "
                    "membership or job role; unassign and assign instead.",
                    code="assignment_immutable",
                )
        if self.membership_id is None or self.job_role_id is None:
            return  # field-level validation reports the missing values
        membership, job_role = self.membership, self.job_role
        if membership.company_id != job_role.company_id:
            raise ValidationError(
                "The job role belongs to a different company than the membership.",
                code="cross_company_job_role",
            )
        self.company_id = membership.company_id
        # New assignments only: existing rows are history and stay valid when
        # the membership is removed or the role is deactivated.
        if self._state.adding:
            if membership.status == CompanyMembership.Status.REMOVED:
                raise ValidationError(
                    "Job roles cannot be assigned to a removed membership.",
                    code="membership_removed",
                )
            if not job_role.is_active:
                raise ValidationError(
                    "Inactive job roles cannot be assigned.",
                    code="job_role_inactive",
                )

    def clean(self):
        super().clean()
        self._enforce_rules()

    def save(self, *args, **kwargs):
        self._enforce_rules()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.membership.status == CompanyMembership.Status.REMOVED:
            raise ProtectedError(
                "Job role assignments of a removed membership are history and "
                "cannot be deleted.",
                {self},
            )
        return super().delete(*args, **kwargs)


def _append_only(name):
    # Imported here: apps.access.models imports this module.
    from apps.access.models import AppendOnlyViolation

    return AppendOnlyViolation(f"{name} is append-only.")


class MembershipJobRoleChangeLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise _append_only("MembershipJobRoleChangeLog")

    def bulk_update(self, *args, **kwargs):
        raise _append_only("MembershipJobRoleChangeLog")

    def delete(self):
        raise _append_only("MembershipJobRoleChangeLog")

    delete.queryset_only = True


class MembershipJobRoleChangeLog(models.Model):
    """
    Who gave or took a job role from a member, and when (Stage 11.1). Append-only, with the
    identity rules of AccessChangeLog and TeamChangeLog (ORM guard here, PostgreSQL trigger in
    the migration). Audit only: job roles grant nothing, so nothing here affects access.

    Coverage: written by ``apps.accounts.services.assign_member_job_role`` /
    ``unassign_member_job_role`` (the company API) only. The Django admin membership form and
    invitation acceptance still call ``assign_job_role`` / ``unassign_job_role`` directly and are
    NOT recorded yet.

    ``source`` values mirror ``apps.access.actors`` (a test asserts it); they are literals here
    because apps.access imports this module.
    """

    class Kind(models.TextChoices):
        ASSIGNED = "assigned", "Job role assigned"
        UNASSIGNED = "unassigned", "Job role unassigned"

    class Source(models.TextChoices):
        API = "api", "API"
        DJANGO_ADMIN = "django_admin", "Django admin"
        SYSTEM = "system", "System"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    target = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="job_role_log_entries", db_index=False,
    )
    job_role = models.ForeignKey(JobRole, on_delete=models.PROTECT, related_name="+", db_index=False)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    actor = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    operator = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="+", null=True, blank=True, db_index=False,
    )
    source = models.CharField(max_length=20, choices=Source.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = MembershipJobRoleChangeLogQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["assigned", "unassigned"]),
                name="accounts_jobrole_log_kind_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(source__in=["api", "django_admin", "system"]),
                name="accounts_jobrole_log_source_valid",
            ),
            # Exactly one identity per human action (as AccessChangeLog).
            models.CheckConstraint(
                condition=(
                    models.Q(source="api", actor__isnull=False, operator__isnull=True)
                    | models.Q(source="django_admin", actor__isnull=False, operator__isnull=True)
                    | models.Q(source="django_admin", actor__isnull=True, operator__isnull=False)
                    | models.Q(source="system", actor__isnull=True, operator__isnull=True)
                ),
                name="accounts_jobrole_log_identity_valid",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "created_at"], name="accounts_jrlog_company_idx"),
            models.Index(fields=["target", "created_at"], name="accounts_jrlog_target_idx"),
        ]

    def __str__(self):
        return f"{self.kind} {self.job_role_id} on {self.target_id}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise _append_only("MembershipJobRoleChangeLog")
        if self.company_id is None and self.target_id is not None:
            self.company_id = self.target.company_id
        for name in ("target", "actor", "job_role"):
            if getattr(self, f"{name}_id") is not None and getattr(self, name).company_id != self.company_id:
                raise ValidationError(f"{name} belongs to a different company.", code="cross_company")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise _append_only("MembershipJobRoleChangeLog")
