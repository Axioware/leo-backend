"""
Stage D2.2c-2 Phase 1: the company's deal types. Defaults, seeding (idempotent, never renaming,
reordering, re-enabling or restoring), the soft-removal rules, deletion refusal, company isolation
and the backfill command.
"""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts import admin as accounts_admin
from apps.accounts.models import Company, User
from apps.accounts.provisioning import provision_workspace
from apps.deal_settings import deal_types as dt
from apps.deal_settings import defaults
from apps.deal_settings.defaults import (
    DEAL_TYPES,
    ensure_default_deal_types,
    plan_default_deal_types,
    seed_new_company_deal_types,
)
from apps.deal_settings.models import DealType, DealTypeDeletionRefused, DealTypeIdentityChangeRefused

pytestmark = pytest.mark.django_db

EXPECTED = [
    ("novation", "Novation"),
    ("cash", "Cash"),
    ("creative", "Creative"),
    ("wholetail", "Wholetail"),
    ("fix_and_flip", "Fix and Flip"),
    ("buy_and_hold", "Buy and Hold"),
    ("jv", "JV"),
    ("retail_listing", "Retail Listing"),
    ("cash_mls", "Cash MLS"),  # D2.2c-3 H1 [OWNER]: built-in, after Retail Listing
    ("pending_on_hold_future", "Pending / On Hold / Future"),  # likewise
]


def company(slug="alpha"):
    return Company.objects.create(name=slug.title(), slug=slug)


def types(c):
    return list(DealType.objects.filter(company=c).order_by("position").values_list("key", "label"))


def test_the_defaults_are_the_documented_types_in_order():
    assert list(DEAL_TYPES) == EXPECTED
    assert dt.RETAIL_LISTING == "retail_listing" and dt.LISTING_KEYS == {"retail_listing"}


def test_seeding_creates_every_default_once_as_builtin_and_enabled():
    c = company()
    created = ensure_default_deal_types(c)
    assert created == [f"deal_type {k}" for k, _ in EXPECTED]
    assert types(c) == EXPECTED
    assert list(DealType.objects.filter(company=c).order_by("position").values_list("position", flat=True)) == list(range(10))
    assert not DealType.objects.filter(company=c).exclude(is_builtin=True, is_enabled=True, removed_at=None).exists()
    assert ensure_default_deal_types(c) == []
    assert plan_default_deal_types(c) == []
    assert DealType.objects.filter(company=c).count() == 10


def test_customised_types_survive_repeated_seeding():
    c = company()
    ensure_default_deal_types(c)
    DealType.objects.filter(company=c, key="cash").update(label="Cash Deal", position=40)
    DealType.objects.filter(company=c, key="jv").update(is_enabled=False)
    # A company's own type (cash_mls is a built-in default since D2.2c-3 H1, so not used here).
    custom = DealType.objects.create(company=c, key="subject_to", label="Subject To", position=11)
    custom.removed_at = timezone.now()
    custom.save()
    before = list(DealType.objects.filter(company=c).order_by("key").values())
    assert ensure_default_deal_types(c) == []
    assert list(DealType.objects.filter(company=c).order_by("key").values()) == before


def test_only_missing_types_are_added():
    c = company()
    DealType.objects.create(company=c, key="cash", label="Our Cash", position=3, is_builtin=True, is_enabled=False)
    created = ensure_default_deal_types(c)
    assert "deal_type cash" not in created and len(created) == 9
    cash = DealType.objects.get(company=c, key="cash")
    assert (cash.label, cash.position, cash.is_enabled) == ("Our Cash", 3, False)


def test_a_company_seeded_before_h1_gains_only_the_two_new_types_after_the_existing_ones():
    c = company()
    for position, (key, label) in enumerate(EXPECTED[:8]):  # the pre-H1 defaults
        DealType.objects.create(company=c, key=key, label=label, position=position, is_builtin=True)
    DealType.objects.filter(company=c, key="jv").update(is_enabled=False, label="Joint Venture")
    before = list(DealType.objects.filter(company=c).order_by("key").values())
    assert plan_default_deal_types(c) == ["deal_type cash_mls", "deal_type pending_on_hold_future"]
    assert ensure_default_deal_types(c) == ["deal_type cash_mls", "deal_type pending_on_hold_future"]
    assert list(DealType.objects.filter(company=c).exclude(key__in=["cash_mls", "pending_on_hold_future"])
                .order_by("key").values()) == before  # existing types untouched
    new = DealType.objects.filter(company=c, key__in=["cash_mls", "pending_on_hold_future"]).order_by("position")
    assert [(t.key, t.label, t.position, t.is_builtin, t.is_enabled, t.removed_at) for t in new] == [
        ("cash_mls", "Cash MLS", 8, True, True, None),
        ("pending_on_hold_future", "Pending / On Hold / Future", 9, True, True, None),
    ]


def test_the_new_builtins_can_be_disabled_but_not_removed_deleted_or_rekeyed():
    c = company()
    ensure_default_deal_types(c)
    for key in (dt.CASH_MLS, dt.PENDING_ON_HOLD_FUTURE):
        t = DealType.objects.get(company=c, key=key)
        t.is_enabled = False
        t.save()
        assert DealType.objects.get(pk=t.pk).is_enabled is False
        with pytest.raises(IntegrityError), transaction.atomic():  # deal_settings_dealtype_builtin_not_removed
            DealType.objects.filter(pk=t.pk).update(removed_at=timezone.now())
        with pytest.raises(DealTypeDeletionRefused):
            t.delete()
        with pytest.raises(DealTypeIdentityChangeRefused):
            DealType.objects.filter(pk=t.pk).update(key=f"{key}_x")
    assert dt.CASH_MLS not in dt.LISTING_KEYS and dt.PENDING_ON_HOLD_FUTURE not in dt.LISTING_KEYS


def test_companies_do_not_share_types():
    a, b = company("alpha"), company("beta")
    ensure_default_deal_types(a)
    assert plan_default_deal_types(b) == [f"deal_type {k}" for k, _ in EXPECTED]
    DealType.objects.filter(company=a, key="cash").update(label="Alpha Cash")
    ensure_default_deal_types(b)
    assert DealType.objects.get(company=b, key="cash").label == "Cash"


def test_keys_are_unique_per_company_but_may_recur_across_companies():
    a, b = company("alpha"), company("beta")
    DealType.objects.create(company=a, key="cash_mls", label="Cash MLS")
    DealType.objects.create(company=b, key="cash_mls", label="Cash MLS")
    with pytest.raises(IntegrityError), transaction.atomic():
        DealType.objects.create(company=a, key="cash_mls", label="Other")


@pytest.mark.parametrize("fields", [
    {"key": "", "label": "Blank key"},
    {"key": "x", "label": ""},
    {"key": "x", "label": " padded "},
])
def test_key_and_label_constraints(fields):
    with pytest.raises(IntegrityError), transaction.atomic():
        DealType.objects.create(company=company(), **fields)


def test_a_builtin_type_can_be_disabled_but_not_removed():
    c = company()
    ensure_default_deal_types(c)
    cash = DealType.objects.get(company=c, key="cash")
    cash.is_enabled = False
    cash.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        DealType.objects.filter(pk=cash.pk).update(removed_at=timezone.now())


def test_a_custom_type_can_be_soft_removed():
    c = company()
    custom = DealType.objects.create(company=c, key="pending", label="Pending")
    custom.removed_at = timezone.now()
    custom.save()
    assert DealType.objects.get(pk=custom.pk).removed_at is not None


def test_deal_types_are_never_deleted():
    c = company()
    ensure_default_deal_types(c)
    custom = DealType.objects.create(company=c, key="pending", label="Pending")
    with pytest.raises(DealTypeDeletionRefused):
        custom.delete()
    with pytest.raises(DealTypeDeletionRefused):
        DealType.objects.filter(company=c).delete()
    assert DealType.objects.filter(company=c).count() == 11


# --- identity: company, key and is_builtin never change ----------------------------------------

IDENTITY_CHANGES = [
    ("key", lambda c: "cash_deal"),
    ("is_builtin", lambda c: False),
    ("company", lambda c: company("beta")),
]


@pytest.mark.parametrize("field, value", IDENTITY_CHANGES, ids=[f for f, _ in IDENTITY_CHANGES])
def test_save_refuses_an_identity_change(field, value):
    c = company()
    ensure_default_deal_types(c)
    cash = DealType.objects.get(company=c, key="cash")
    setattr(cash, field, value(c))
    with pytest.raises(DealTypeIdentityChangeRefused):
        cash.save()
    with pytest.raises(DealTypeIdentityChangeRefused):
        cash.save(update_fields=[field])
    assert DealType.objects.filter(company=c, key="cash", is_builtin=True).exists()


@pytest.mark.parametrize("field, value", IDENTITY_CHANGES, ids=[f for f, _ in IDENTITY_CHANGES])
def test_queryset_update_and_bulk_update_refuse_an_identity_change(field, value):
    c = company()
    ensure_default_deal_types(c)
    new = value(c)
    with pytest.raises(DealTypeIdentityChangeRefused):
        DealType.objects.filter(company=c, key="cash").update(**{field: new})
    cash = DealType.objects.get(company=c, key="cash")
    setattr(cash, field, new)
    with pytest.raises(DealTypeIdentityChangeRefused):
        DealType.objects.bulk_update([cash], [field])
    assert DealType.objects.filter(company=c, key="cash", is_builtin=True).exists()


def test_company_id_is_refused_like_company():
    c = company()
    ensure_default_deal_types(c)
    other = company("beta")
    with pytest.raises(DealTypeIdentityChangeRefused):
        DealType.objects.filter(company=c).update(company_id=other.pk)
    cash = DealType.objects.get(company=c, key="cash")
    cash.company_id = other.pk
    with pytest.raises(DealTypeIdentityChangeRefused):
        cash.save(update_fields=["company"])


def test_a_custom_type_cannot_become_builtin():
    c = company()
    custom = DealType.objects.create(company=c, key="pending", label="Pending")
    custom.is_builtin = True
    with pytest.raises(DealTypeIdentityChangeRefused):
        custom.save()
    assert DealType.objects.get(pk=custom.pk).is_builtin is False


def test_label_position_enabled_and_removal_stay_editable():
    c = company()
    ensure_default_deal_types(c)
    cash = DealType.objects.get(company=c, key="cash")
    cash.label, cash.position, cash.is_enabled = "Cash Deal", 30, False
    cash.save()
    cash.is_enabled = True
    cash.save(update_fields=["is_enabled"])
    DealType.objects.filter(pk=cash.pk).update(label="Cash", position=1)
    custom = DealType.objects.create(company=c, key="pending", label="Pending")
    custom.removed_at = timezone.now()
    custom.save(update_fields=["removed_at"])
    custom.label = "Pending (old)"
    DealType.objects.bulk_update([custom], ["label"])
    cash.refresh_from_db()
    assert (cash.label, cash.position, cash.is_enabled, cash.key, cash.is_builtin) == ("Cash", 1, True, "cash", True)
    assert DealType.objects.get(pk=custom.pk).label == "Pending (old)"


def test_saving_an_unchanged_type_with_its_identity_in_update_fields_is_allowed():
    c = company()
    ensure_default_deal_types(c)
    cash = DealType.objects.get(company=c, key="cash")
    cash.save(update_fields=["key", "is_builtin", "company", "label"])


def test_a_type_cannot_be_renamed_so_seeding_never_recreates_it():
    c = company()
    ensure_default_deal_types(c)
    with pytest.raises(DealTypeIdentityChangeRefused):
        DealType.objects.filter(company=c, key="jv").update(key="joint_venture")
    assert ensure_default_deal_types(c) == []
    assert DealType.objects.filter(company=c, label="JV").count() == 1


def test_new_company_seeding_writes_everything_and_never_duplicates():
    c = company()
    with transaction.atomic():
        assert len(seed_new_company_deal_types(c)) == 10
    assert plan_default_deal_types(c) == []
    with pytest.raises(IntegrityError), transaction.atomic():
        seed_new_company_deal_types(c)


@pytest.mark.django_db(transaction=True)
def test_new_company_seeding_refuses_outside_a_transaction():
    with pytest.raises(RuntimeError):
        seed_new_company_deal_types(company())


def test_provisioning_seeds_the_types():
    owner = User.objects.create_user(email="owner@example.com", password="pw-12345!x")
    workspace = provision_workspace(owner, "Acme Homes")
    assert types(workspace.company) == EXPECTED
    assert plan_default_deal_types(workspace.company) == []


def test_a_company_added_in_the_admin_gets_the_types(client):
    client.force_login(User.objects.create_superuser(email="root@example.com", password="pw-12345!x"))
    response = client.post(reverse("admin:accounts_company_add"), {
        "name": "Acme Homes", "slug": "acme", "status": "trial", "timezone": "UTC",
    })
    assert response.status_code == 302, response.content[:500]
    assert types(Company.objects.get(slug="acme")) == EXPECTED


def test_the_admin_uses_the_shared_helper():
    assert accounts_admin.ensure_default_deal_types is defaults.ensure_default_deal_types


def test_backfill_command_dry_run_then_apply():
    c = company()
    out = StringIO()
    call_command("seed_default_deal_types", stdout=out)
    assert "Dry run" in out.getvalue() and "= 10 deal type(s) to create" in out.getvalue()
    assert not DealType.objects.filter(company=c).exists()
    out = StringIO()
    call_command("seed_default_deal_types", "--company", "alpha", "--apply", stdout=out)
    assert "= 10 deal type(s) created" in out.getvalue() and "Applied." in out.getvalue()
    out = StringIO()
    call_command("seed_default_deal_types", "--apply", stdout=out)
    assert "nothing missing" in out.getvalue() and "= 0 deal type(s) created" in out.getvalue()


def test_backfill_includes_suspended_companies():
    c = company()
    Company.objects.filter(pk=c.pk).update(status="suspended")
    call_command("seed_default_deal_types", "--apply", stdout=StringIO())
    assert types(c) == EXPECTED


def test_backfill_unknown_company():
    with pytest.raises(CommandError):
        call_command("seed_default_deal_types", "--company", "nope", stdout=StringIO())
