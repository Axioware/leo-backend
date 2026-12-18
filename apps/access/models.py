from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from apps.accounts.models import Company, CompanyMembership
from apps.common.models import TimeStampedModel, UUIDModel

from . import registry


class Permission(UUIDModel, TimeStampedModel):
    """
    Global catalog row (not per company). Mirrors apps.access.registry, which
    is the source of truth; ``manage.py sync_permissions`` keeps them aligned.
    A permission removed from the registry is retired (``is_active=False``),
    never deleted, so stored overrides keep a valid target.
    """

    class Kind(models.TextChoices):
        BOOLEAN = registry.BOOLEAN, "Boolean"
        CHOICE = registry.CHOICE, "Choice"

    class Action(models.TextChoices):
        VIEW = registry.VIEW, "View"
        CREATE = registry.CREATE, "Create"
        EDIT = registry.EDIT, "Edit"
        DELETE = registry.DELETE, "Delete"
        EXPORT = registry.EXPORT, "Export"
        USE = registry.USE, "Use"
        MANAGE = registry.MANAGE, "Manage"
        SCOPE = registry.SCOPE, "Scope"
        LEVEL = registry.LEVEL, "Level"

    code = models.CharField(max_length=100, unique=True)
    module = models.CharField(max_length=50)
    action = models.CharField(max_length=20, choices=Action.choices)
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.BOOLEAN)
    # Ordered, lowest first. Empty for boolean permissions.
    choices = models.JSONField(default=list, blank=True)
    admin_only = models.BooleanField(default=False)
    read_only_safe = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=Q(code=Lower("code")), name="access_permission_code_lowercase"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=[registry.BOOLEAN, registry.CHOICE]),
                name="access_permission_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(action__in=list(registry.ACTIONS)),
                name="access_permission_action_valid",
            ),
        ]

    def __str__(self):
        return self.code


class MembershipPermissionQuerySet(models.QuerySet):
    IMMUTABLE_FIELDS = frozenset(
        {"membership", "membership_id", "permission", "permission_id", "company", "company_id"}
    )

    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        for obj in objs:
            obj._enforce_rules()
        return super().bulk_create(objs, *args, **kwargs)

    def update(self, **kwargs):
        if self.IMMUTABLE_FIELDS & kwargs.keys():
            raise ValidationError(
                "An override cannot be moved to another membership or permission.",
                code="override_immutable",
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        if self.IMMUTABLE_FIELDS & set(fields):
            raise ValidationError(
                "An override cannot be moved to another membership or permission.",
                code="override_immutable",
            )
        return super().bulk_update(objs, fields, *args, **kwargs)


class MembershipPermission(UUIDModel, TimeStampedModel):
    """
    A company-specific override for one membership: grant or deny one
    permission (with a value for choice permissions). Defaults are NOT stored
    here; they live in the registry. Absence of a row means "baseline".

    WRITE PATH: apps.access.services (added in a later stage) validates the
    actor, the grant ceiling, the access level of the target and the last-admin
    rule inside a transaction. The rules below are the per-row safety net:

      * same company, also enforced by composite foreign keys in PostgreSQL
        (company_id, membership_id) and (company_id, granted_by_id);
      * the value must fit the permission (boolean: none; choice: one of its
        choices; deny: none);
      * new rows cannot target a retired permission;
      * membership and permission of an existing row cannot be changed.
    Rules that depend on the membership's CURRENT access level (admin-only,
    Read Only) are application-level only: a database constraint cannot read
    another table's mutable column. The resolver re-applies them on every read.
    """

    class Effect(models.TextChoices):
        GRANT = "grant", "Grant"
        DENY = "deny", "Deny"

    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="+",
        db_index=False,  # covered by the (company, permission) index below
    )
    membership = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="permission_overrides",
        db_index=False,  # covered by the unique (membership, permission) constraint
    )
    permission = models.ForeignKey(
        Permission, on_delete=models.PROTECT, related_name="overrides", db_index=False
    )
    effect = models.CharField(max_length=10, choices=Effect.choices)
    value = models.CharField(max_length=50, blank=True, default="")
    granted_by = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True,
    )

    objects = MembershipPermissionQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "permission"], name="access_membershippermission_unique"
            ),
            models.CheckConstraint(
                condition=Q(effect__in=["grant", "deny"]),
                name="access_membershippermission_effect_valid",
            ),
            models.CheckConstraint(
                condition=Q(effect="grant") | Q(value=""),
                name="access_membershippermission_deny_no_value",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "permission"], name="access_mp_company_perm_idx"),
        ]

    def __str__(self):
        return f"{self.effect} {self.permission_id} for {self.membership_id}"

    def _enforce_rules(self):
        if self.membership_id is None or self.permission_id is None:
            return  # field validation reports missing values
        if not self._state.adding and self.pk is not None:
            stored = (
                type(self)._default_manager.filter(pk=self.pk)
                .values_list("membership_id", "permission_id", "company_id").first()
            )
            if stored is not None and stored != (
                self.membership_id, self.permission_id, self.company_id
            ):
                raise ValidationError(
                    "An override cannot be moved to another membership or permission.",
                    code="override_immutable",
                )
        membership, permission = self.membership, self.permission
        self.company_id = membership.company_id
        if self.granted_by_id is not None and self.granted_by.company_id != membership.company_id:
            raise ValidationError(
                "The granting membership belongs to a different company.",
                code="cross_company_granted_by",
            )
        try:
            definition = registry.get_definition(permission.code)
        except registry.UnknownPermission:
            raise ValidationError(
                "Unknown permission.", code="unknown_permission"
            ) from None
        try:
            definition.validate_override(self.effect, self.value)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_override_value") from None
        # Checked against the database, not the (possibly stale) instance.
        if self._state.adding and not Permission.objects.filter(
            pk=permission.pk, is_active=True
        ).exists():
            raise ValidationError(
                "This permission is retired and cannot be assigned.",
                code="permission_retired",
            )

    def clean(self):
        super().clean()
        self._enforce_rules()

    def save(self, *args, **kwargs):
        self._enforce_rules()
        super().save(*args, **kwargs)


class AppendOnlyViolation(Exception):
    """Raised when code tries to change or delete an AccessChangeLog row."""


class AccessChangeLogQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AppendOnlyViolation("AccessChangeLog is append-only.")

    def bulk_update(self, *args, **kwargs):
        raise AppendOnlyViolation("AccessChangeLog is append-only.")

    def delete(self):
        raise AppendOnlyViolation("AccessChangeLog is append-only.")

    delete.queryset_only = True


class AccessChangeLog(UUIDModel):
    """
    Who changed whose access, and how. Append-only: enforced here for ORM use
    and by a PostgreSQL trigger (migration) for everything else.

    Who acted is recorded exactly once, never both:
      * api          -> ``actor`` (the acting membership); ``operator`` NULL
      * django_admin -> ``actor`` if the operator holds an active membership in
                        that company, otherwise ``operator`` (the global user)
      * system       -> both NULL
    A database check enforces these combinations. No secrets are stored.
    """

    class Kind(models.TextChoices):
        ACCESS_LEVEL = "access_level", "Access level changed"
        STATUS = "status", "Membership status changed"
        GRANT = "grant", "Permission granted"
        DENY = "deny", "Permission denied"
        CLEARED = "cleared", "Override cleared"
        # An Admin's approval of a never-activated member's stored access as it
        # is (see services.approve_pending_access).
        APPROVED = "approved", "Pending access approved"
        # The initial access level of a membership, recorded once, first, by
        # services.record_membership_created (Django admin, invitations ...).
        CREATED = "created", "Membership created"

    class Source(models.TextChoices):
        API = "api", "API"
        DJANGO_ADMIN = "django_admin", "Django admin"
        SYSTEM = "system", "System"

    company = models.ForeignKey(
        Company, on_delete=models.PROTECT, related_name="+", db_index=False
    )
    actor = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    # The platform operator (global user) who made a Django-admin change while
    # holding no active membership in the company. Never set together with actor.
    operator = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="+",
        null=True, blank=True, db_index=False,
    )
    source = models.CharField(max_length=20, choices=Source.choices)
    target = models.ForeignKey(
        CompanyMembership, on_delete=models.PROTECT, related_name="access_log_entries",
        db_index=False,
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    permission = models.ForeignKey(
        Permission, on_delete=models.PROTECT, related_name="+", null=True, blank=True,
        db_index=False,
    )
    old_value = models.CharField(max_length=255, blank=True, default="")
    new_value = models.CharField(max_length=255, blank=True, default="")
    # 1, 2, 3 ... per target membership, assigned by the services in the same
    # INSERT while holding the company lock, so it gives the order in which the
    # changes were made (created_at cannot: ties and clock skew). NULL for rows
    # written before it existed or outside the services: their order is unknown.
    sequence = models.PositiveBigIntegerField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AccessChangeLogQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        # Explicit platform-operator authority for Django-admin changes. Plain
        # staff users do NOT have it; superusers (explicit by definition) do.
        permissions = [
            ("operate_company_access", "Can change company access as a platform operator"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "access_level", "status", "grant", "deny", "cleared", "approved", "created",
                    ]
                ),
                name="access_changelog_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(source__in=["api", "django_admin", "system"]),
                name="access_changelog_source_valid",
            ),
            # Permission changes name the permission; access/status changes do not.
            models.CheckConstraint(
                condition=(
                    Q(kind__in=["access_level", "status", "created"], permission__isnull=True)
                    | Q(kind__in=["grant", "deny", "cleared"], permission__isnull=False)
                    | Q(kind="approved")  # the level (no permission) or one override
                ),
                name="access_changelog_permission_matches_kind",
            ),
            # Exactly one identity per human action (see class docstring).
            models.CheckConstraint(
                condition=(
                    Q(source="api", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=False, operator__isnull=True)
                    | Q(source="django_admin", actor__isnull=True, operator__isnull=False)
                    | Q(source="system", actor__isnull=True, operator__isnull=True)
                ),
                name="access_changelog_identity_valid",
            ),
            models.UniqueConstraint(
                fields=["target", "sequence"], name="access_log_target_sequence_unique"
            ),
        ]
        indexes = [
            models.Index(fields=["company", "created_at"], name="access_log_company_time_idx"),
            models.Index(fields=["target", "created_at"], name="access_log_target_time_idx"),
        ]

    def __str__(self):
        return f"{self.kind} on {self.target_id}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyViolation("AccessChangeLog is append-only.")
        if self.target_id is not None:
            if self.company_id is None:
                self.company_id = self.target.company_id
            elif self.company_id != self.target.company_id:
                raise ValidationError("Target belongs to a different company.", code="cross_company")
        if self.actor_id is not None and self.actor.company_id != self.company_id:
            raise ValidationError("Actor belongs to a different company.", code="cross_company")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation("AccessChangeLog is append-only.")
