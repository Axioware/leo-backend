"""
Stage D2.2c-1: the company's move-form option lists (LEO "Settings, Deals").

  MoveReason             the cold reasons and the dead reasons, one flat list per kind
  CancellationCategory   first step of the cancellation reason
  CancellationReason     second step: the reasons of one category
  DealType               the deal types of the hand-off form (D2.2c-2 Phase 1)
  HandoffDefaults        the company's default Dispo and TC for the hand-off form (D2.2c-3 H5)

Evidence labels: [LEO] direct live observation, [DOC] the supplied specification, [CODE] the
current backend, [INF] inferred, [UNK] unknown.

  [DOC] Settings, Deals, "Dead & Cold Reasons": dead reasons are "asked when a lead is marked
  Dead", cold reasons are "asked when moving to a cold board"; cancellation reasons are "asked when
  a deal is moved to Cancelled", two levels (category, then reason), "each with Disable and Add";
  each category's "Other" reason "needs a note".

Every option has a stable machine ``key`` that never changes and a ``label`` that may, like
boards and stages, so a renamed option keeps its identity. ``is_builtin`` marks the seeded
defaults (``defaults.py``); nothing here deletes an option.

``is_enabled``: on ``CancellationCategory`` and ``CancellationReason`` it is LEO's Disable control
[DOC] [LEO]. On ``MoveReason`` it is NOT a LEO control: cold and dead reasons have Net/Excluded
settings and no Disable [LEO]. There it is an internal technical column: nothing sets it (no API,
admin or seeder writes it; it stays True), and the move-form read skips a row only if it were False.
Whether to drop it is a later schema decision (D2.2c-1a).

NOT modelled yet (no consumer in this milestone): the cold and dead reasons' Net/Excluded setting
[DOC] [LEO] and the "which dead reasons Leo may re-engage" setting [DOC], and any campaign or bot
setting (hidden until Automations).

DEAL TYPES (D2.2c-2 Phase 1). [DOC] "Built-in set (can only be disabled) ... Custom (can be
removed) ... Disable (hides from the dropdown without changing existing deals)". So a type row is
never deleted: built-ins are only disabled (``is_enabled``); a custom type is "removed" by setting
``removed_at`` [PROP], so every deal keeps its type. The ORM refuses ``delete()`` and PostgreSQL
refuses a DELETE (trigger ``deal_settings_dealtype_guard``, migration 0002). The stable ``key``
decides behaviour (``deal_types.LISTING_KEYS``); deals copy it, and a composite foreign key
``(company_id, deal_type_id, deal_type_key) -> dealtype(company_id, id, key)`` makes PostgreSQL
refuse changing the key of a type any deal uses.

A type's IDENTITY (``company``, ``key``, ``is_builtin``) never changes after creation, referenced
or not: a renamed key would make seeding add the built-in again, and flipping ``is_builtin`` would
let a built-in be removed (or a custom type pose as built-in). ``save()``, ``QuerySet.update()``
and ``bulk_update()`` refuse such a change (``DealTypeIdentityChangeRefused``), and the same
PostgreSQL trigger refuses it in an UPDATE. Label, position, ``is_enabled`` and ``removed_at``
stay editable (``removed_at`` for custom types only, by the check constraint).

TENANCY. Every table has ``company``; the reason's category is ALSO covered by the composite
foreign key ``(company_id, category_id) -> cancellationcategory(company_id, id)`` added by the
migration, so PostgreSQL refuses a reason filed under another company's category, and ``save()``
refuses it first.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Trim

from apps.accounts.models import Company, CompanyMembership
from apps.common.models import TimeStampedModel, UUIDModel, check_same_company


def _label_trimmed(prefix):
    return models.CheckConstraint(condition=Q(label=Trim("label")) & Q(label__gt=""), name=f"{prefix}_label_trimmed")


def _key_present(prefix):
    return models.CheckConstraint(condition=Q(key__gt=""), name=f"{prefix}_key_present")


class MoveReason(UUIDModel, TimeStampedModel):
    class Kind(models.TextChoices):
        COLD = "cold", "Cold reason"
        DEAD = "dead", "Dead reason"

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    key = models.SlugField(max_length=64)  # stable identity within (company, kind); never changes
    label = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)
    is_builtin = models.BooleanField(default=False)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["kind", "position", "label"]
        constraints = [
            models.UniqueConstraint(fields=["company", "kind", "key"], name="deal_settings_reason_kind_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="deal_settings_reason_company_id_unique"),
            # D2.2c-2 Phase 2: the target of the gate record's (company, reason, kind) foreign key.
            models.UniqueConstraint(fields=["company", "id", "kind"], name="deal_settings_reason_id_kind_unique"),
            models.CheckConstraint(condition=Q(kind__in=["cold", "dead"]), name="deal_settings_reason_kind_valid"),
            _key_present("deal_settings_reason"),
            _label_trimmed("deal_settings_reason"),
        ]
        indexes = [models.Index(fields=["company", "kind", "position"], name="dealset_reason_list_idx")]

    def __str__(self):
        return self.label


class CancellationCategory(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    key = models.SlugField(max_length=64)  # stable identity within the company; never changes
    label = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)
    is_builtin = models.BooleanField(default=False)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "label"]
        verbose_name_plural = "cancellation categories"
        constraints = [
            models.UniqueConstraint(fields=["company", "key"], name="deal_settings_category_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="deal_settings_category_company_id_unique"),
            _key_present("deal_settings_category"),
            _label_trimmed("deal_settings_category"),
        ]
        indexes = [models.Index(fields=["company", "position"], name="dealset_category_list_idx")]

    def __str__(self):
        return self.label


class CancellationReason(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    category = models.ForeignKey(CancellationCategory, on_delete=models.PROTECT, related_name="reasons", db_index=False)
    key = models.SlugField(max_length=64)  # stable identity within the category ("other" recurs per category)
    label = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)
    requires_note = models.BooleanField(default=False)  # [DOCUMENTED] "Other, needs a note"
    is_builtin = models.BooleanField(default=False)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["category", "position", "label"]
        constraints = [
            models.UniqueConstraint(fields=["category", "key"], name="deal_settings_creason_category_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="deal_settings_creason_company_id_unique"),
            # D2.2c-2 Phase 2: the target of the gate record's (company, category, reason) foreign key.
            models.UniqueConstraint(fields=["company", "category", "id"], name="deal_settings_creason_category_id_unique"),
            _key_present("deal_settings_creason"),
            _label_trimmed("deal_settings_creason"),
        ]
        indexes = [models.Index(fields=["category", "position"], name="dealset_creason_list_idx")]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        check_same_company(self, "category")
        super().save(*args, **kwargs)


class DealTypeDeletionRefused(Exception):
    """A deal type is never deleted: disable it (built-in) or set ``removed_at`` (custom)."""


class DealTypeIdentityChangeRefused(Exception):
    """A deal type's company, key and built-in flag are fixed when it is created."""


# The identity of a deal type: fixed at creation (model, queryset and PostgreSQL trigger).
DEAL_TYPE_IDENTITY = ("company_id", "key", "is_builtin")
_IDENTITY_NAMES = frozenset({"company", *DEAL_TYPE_IDENTITY})


def _refuse_identity(fields):
    changed = sorted(_IDENTITY_NAMES.intersection(fields))
    if changed:
        raise DealTypeIdentityChangeRefused(
            f"A deal type's company, key and built-in flag never change (attempted: {', '.join(changed)})."
        )


class _DealTypeQuerySet(models.QuerySet):
    def delete(self):
        raise DealTypeDeletionRefused("Deal types are never deleted; disable or remove (removed_at) them instead.")

    def update(self, **kwargs):
        _refuse_identity(kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        _refuse_identity(fields)
        return super().bulk_update(objs, fields, *args, **kwargs)


class DealType(UUIDModel, TimeStampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    key = models.SlugField(max_length=64)  # stable identity within the company; never changes
    label = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)
    is_builtin = models.BooleanField(default=False)
    is_enabled = models.BooleanField(default=True)  # [DOC] Disable: hidden from the dropdown
    removed_at = models.DateTimeField(null=True, blank=True)  # custom types only: soft "Remove" [PROP]

    objects = _DealTypeQuerySet.as_manager()

    class Meta:
        ordering = ["position", "label"]
        constraints = [
            models.UniqueConstraint(fields=["company", "key"], name="deal_settings_dealtype_key_unique"),
            models.UniqueConstraint(fields=["company", "id"], name="deal_settings_dealtype_company_id_unique"),
            # The target of the deals' key-carrying composite foreign key.
            models.UniqueConstraint(fields=["company", "id", "key"], name="deal_settings_dealtype_id_key_unique"),
            _key_present("deal_settings_dealtype"),
            _label_trimmed("deal_settings_dealtype"),
            # [DOC] built-in types can only be disabled, never removed.
            models.CheckConstraint(
                condition=Q(is_builtin=False) | Q(removed_at__isnull=True), name="deal_settings_dealtype_builtin_not_removed",
            ),
        ]
        indexes = [models.Index(fields=["company", "position"], name="dealset_dealtype_list_idx")]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        # An UPDATE: compare the identity with the stored row (one read; deal types are rarely edited).
        if not self._state.adding:
            update_fields = kwargs.get("update_fields")
            checked = [f for f in DEAL_TYPE_IDENTITY
                       if update_fields is None or f in update_fields or f.removesuffix("_id") in update_fields]
            if checked:
                stored = type(self)._base_manager.using(kwargs.get("using") or self._state.db).filter(
                    pk=self.pk).values_list(*checked).first()
                if stored is not None:
                    _refuse_identity(f for f, old in zip(checked, stored) if getattr(self, f) != old)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DealTypeDeletionRefused("Deal types are never deleted; disable or remove (removed_at) them instead.")


class HandoffDefaults(UUIDModel, TimeStampedModel):
    """
    D2.2c-3 H5: the company's default Dispo (``operations`` seat) and default TC (``tc`` seat), which
    the Under Contract hand-off form preselects (``apps.deal_settings.handoff``). At most one row per
    company; no row means "no defaults" (nothing is seeded or backfilled). Either default may be
    unset. A default is a COMPANY MEMBERSHIP (never a user/account), and it is only ever a
    suggestion: the form offers it only while the member is still eligible for the seat, and the
    hand-off itself still validates the submitted holders (H2/H3 rules, unchanged).

    Tenancy: ``save()`` refuses a member of another company, and PostgreSQL refuses it too, through
    the composite foreign keys ``(company_id, dispo_id)`` / ``(company_id, tc_id)`` ->
    ``accounts_companymembership(company_id, id)`` added by migration 0004 (a NULL skips the check).
    Job roles are not copied here: eligibility is always read live.
    """

    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="+", db_index=False)
    dispo = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    tc = models.ForeignKey(CompanyMembership, on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        verbose_name_plural = "handoff defaults"
        constraints = [
            models.UniqueConstraint(fields=["company"], name="deal_settings_handoffdefaults_company_unique"),
        ]

    def __str__(self):
        return f"handoff defaults ({self.company_id})"

    def save(self, *args, **kwargs):
        check_same_company(self, "dispo", "tc")
        super().save(*args, **kwargs)
