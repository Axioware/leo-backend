"""Stage D2.2c-1: the default move-form options, seeding (idempotent, never overwriting), the backfill command."""

from io import StringIO

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import reverse

from apps.accounts import admin as accounts_admin
from apps.accounts.models import Company, User
from apps.accounts.provisioning import provision_workspace
from apps.deal_settings import defaults
from apps.deal_settings.defaults import (
    CANCELLATION,
    COLD_REASONS,
    DEAD_REASONS,
    ensure_default_move_options,
    plan_default_move_options,
    seed_new_company_move_options,
)
from apps.deal_settings.models import CancellationCategory, CancellationReason, MoveReason

pytestmark = pytest.mark.django_db

CANCEL_REASON_COUNT = sum(len(r) for *_, r in CANCELLATION)
TOTAL = len(COLD_REASONS) + len(DEAD_REASONS) + len(CANCELLATION) + CANCEL_REASON_COUNT


def company(slug="alpha"):
    return Company.objects.create(name=slug.title(), slug=slug)


def labels(c, kind):
    return list(MoveReason.objects.filter(company=c, kind=kind).order_by("position").values_list("label", flat=True))


def tree(c):
    return {
        cat.label: list(cat.reasons.order_by("position").values_list("label", "requires_note"))
        for cat in CancellationCategory.objects.filter(company=c).order_by("position")
    }


def test_seeding_creates_every_documented_option_once():
    c = company()
    created = ensure_default_move_options(c)
    assert len(created) == TOTAL == 3 + 18 + 4 + 9
    assert labels(c, "cold") == ["Low equity", "Price too high", "Not ready"]
    assert labels(c, "dead") == [
        "Sold", "Not Selling", "Listed", "Wrong Number", "Non Seller", "Spam", "Not Motivated", "Price Too High",
        "Unresponsive", "Duplicate", "Out of Market", "Seller Backed Out", "Underwriting", "Title Issues",
        "Opted Out", "No Equity", "Mobile Home on Leased Land", "Contract Cancelled",
    ]
    assert tree(c) == {
        "Underwriting": [("Overestimated ARV / List Price", False), ("Underestimated Rehab Budget", False), ("Other", True)],
        "Seller Issues": [("Seller backed out / Ghosted us", False), ("Seller owes too much", False), ("Other", True)],
        "Title Issues": [],
        "Seller Not Disclosing": [
            ("Seller misled us on condition", False), ("Seller was unaware of condition", False), ("Other", True),
        ],
    }
    assert not MoveReason.objects.filter(is_builtin=False).exists()
    assert not MoveReason.objects.filter(is_enabled=False).exists()
    assert ensure_default_move_options(c) == [] and plan_default_move_options(c) == []
    assert MoveReason.objects.filter(company=c).count() == 21


def test_dead_reasons_are_the_18_live_ones_with_contract_cancelled_last():
    c = company()
    ensure_default_move_options(c)
    dead = MoveReason.objects.filter(company=c, kind="dead").order_by("position")
    assert dead.count() == len(DEAD_REASONS) == len({k for k, _ in DEAD_REASONS}) == 18
    assert len({label for _, label in DEAD_REASONS}) == 18  # distinct
    last = dead.last()
    assert (last.key, last.label, last.position, last.is_builtin) == ("contract_cancelled", "Contract Cancelled", 17, True)


def test_seller_issues_has_one_combined_reason():
    c = company()
    ensure_default_move_options(c)
    seller = CancellationCategory.objects.get(company=c, key="seller_issues")
    assert list(seller.reasons.order_by("position").values_list("key", "label", "requires_note")) == [
        ("seller_backed_out_ghosted_us", "Seller backed out / Ghosted us", False),
        ("seller_owes_too_much", "Seller owes too much", False),
        ("other", "Other", True),
    ]
    assert not CancellationReason.objects.filter(key__in=["seller_backed_out", "ghosted_us"]).exists()
    assert not CancellationReason.objects.filter(label__in=["Seller backed out", "Ghosted us"]).exists()


def test_a_company_seeded_with_the_earlier_defaults_gains_contract_cancelled_and_keeps_its_seller_issues():
    """A company seeded before D2.2c-1a (17 dead reasons, two separate seller reasons): the next run adds
    the missing dead reason and leaves the existing Seller Issues category exactly as it is (no merge,
    rename or delete)."""
    c = company()
    ensure_default_move_options(c)
    MoveReason.objects.filter(company=c, key="contract_cancelled").delete()
    seller = CancellationCategory.objects.get(company=c, key="seller_issues")
    seller.reasons.all().delete()
    for i, (key, label) in enumerate([("seller_backed_out", "Seller backed out"), ("ghosted_us", "Ghosted us"),
                                      ("seller_owes_too_much", "Seller owes too much"), ("other", "Other")]):
        CancellationReason.objects.create(company=c, category=seller, key=key, label=label, position=i,
                                          requires_note=key == "other", is_builtin=True)
    before = list(seller.reasons.order_by("position").values_list("pk", "key", "label", "position", "requires_note"))
    assert plan_default_move_options(c) == ["dead_reason contract_cancelled"]
    assert ensure_default_move_options(c) == ["dead_reason contract_cancelled"]
    assert MoveReason.objects.get(company=c, key="contract_cancelled").label == "Contract Cancelled"
    assert list(seller.reasons.order_by("position").values_list("pk", "key", "label", "position", "requires_note")) == before
    assert ensure_default_move_options(c) == []


def test_title_issues_stays_empty_and_is_never_filled_in():
    c = company()
    ensure_default_move_options(c)
    ensure_default_move_options(c)
    assert not CancellationReason.objects.filter(category__company=c, category__key="title_issues").exists()


def test_customised_options_survive_repeated_seeding():
    c = company()
    ensure_default_move_options(c)
    MoveReason.objects.filter(company=c, kind="dead", key="spam").update(label="Junk", position=40)
    CancellationReason.objects.filter(company=c, category__key="seller_issues", key="seller_owes_too_much").update(
        is_enabled=False,
    )  # LEO's Disable exists for cancellation options only [LEO]
    custom = MoveReason.objects.create(company=c, kind="cold", key="moving_away", label="Moving away", position=9)
    other = CancellationCategory.objects.get(company=c, key="underwriting")
    other.reasons.filter(key="other").update(label="Something else", requires_note=False)
    title = CancellationCategory.objects.get(company=c, key="title_issues")
    CancellationReason.objects.create(company=c, category=title, key="lien_found", label="Lien found")
    for _ in range(2):
        assert ensure_default_move_options(c) == []
        call_command("seed_default_move_options", "--apply", stdout=StringIO())
    spam = MoveReason.objects.get(company=c, kind="dead", key="spam")
    assert (spam.label, spam.position) == ("Junk", 40)
    assert not CancellationReason.objects.get(company=c, category__key="seller_issues", key="seller_owes_too_much").is_enabled
    assert MoveReason.objects.filter(pk=custom.pk, is_builtin=False).exists()
    assert other.reasons.values_list("label", "requires_note").get(key="other") == ("Something else", False)
    assert list(title.reasons.values_list("key", flat=True)) == ["lien_found"]


def test_missing_options_are_added_but_an_existing_category_keeps_its_reasons():
    c = company()
    ensure_default_move_options(c)
    MoveReason.objects.filter(company=c, kind="cold", key="not_ready").delete()
    CancellationReason.objects.filter(category__company=c, category__key="seller_issues", key="seller_backed_out_ghosted_us").delete()
    seller = CancellationCategory.objects.get(company=c, key="seller_not_disclosing")
    seller.reasons.all().delete()
    seller.delete()
    assert plan_default_move_options(c) == [
        "cold_reason not_ready", "cancellation_category seller_not_disclosing",
        "cancellation_reason seller_not_disclosing/seller_misled_us_on_condition",
        "cancellation_reason seller_not_disclosing/seller_was_unaware_of_condition",
        "cancellation_reason seller_not_disclosing/other",
    ]
    assert len(ensure_default_move_options(c)) == 5
    assert not CancellationReason.objects.filter(category__company=c, key="seller_backed_out_ghosted_us").exists()  # never re-added
    assert MoveReason.objects.filter(company=c, kind="cold", key="not_ready").exists()


def test_companies_do_not_share_options():
    a, b = company("alpha"), company("beta")
    ensure_default_move_options(a)
    assert MoveReason.objects.filter(company=b).count() == 0
    assert len(ensure_default_move_options(b)) == TOTAL
    assert MoveReason.objects.filter(company=a).count() == MoveReason.objects.filter(company=b).count() == 21


def test_a_reason_cannot_be_filed_under_another_companys_category():
    a, b = company("alpha"), company("beta")
    ensure_default_move_options(a)
    theirs = CancellationCategory.objects.get(company=a, key="underwriting")
    with pytest.raises(ValidationError):
        CancellationReason(company=b, category=theirs, key="x", label="X").save()


@pytest.mark.parametrize("model, fields", [
    (MoveReason, {"kind": "cold", "key": "low_equity", "label": "Again"}),
    (CancellationCategory, {"key": "underwriting", "label": "Again"}),
])
def test_keys_are_unique_per_company(model, fields):
    c = company()
    ensure_default_move_options(c)
    with pytest.raises(IntegrityError), transaction.atomic():
        model.objects.create(company=c, **fields)


def test_the_same_reason_key_may_recur_across_categories_but_not_within_one():
    c = company()
    ensure_default_move_options(c)
    assert CancellationReason.objects.filter(category__company=c, key="other").count() == 3
    cat = CancellationCategory.objects.get(company=c, key="underwriting")
    with pytest.raises(IntegrityError), transaction.atomic():
        CancellationReason.objects.create(company=c, category=cat, key="other", label="Other 2")


@pytest.mark.parametrize("fields", [
    {"kind": "warm", "key": "x", "label": "X"},
    {"kind": "cold", "key": "", "label": "X"},
    {"kind": "cold", "key": "x", "label": " X"},
    {"kind": "cold", "key": "x", "label": ""},
])
def test_reason_constraints(fields):
    c = company()
    with pytest.raises(IntegrityError), transaction.atomic():
        MoveReason.objects.create(company=c, **fields)


def test_new_company_seeding_writes_everything_and_never_duplicates():
    c = company()
    with transaction.atomic():
        assert len(seed_new_company_move_options(c)) == TOTAL
    assert plan_default_move_options(c) == []
    with pytest.raises(IntegrityError), transaction.atomic():
        seed_new_company_move_options(c)


@pytest.mark.django_db(transaction=True)
def test_new_company_seeding_refuses_outside_a_transaction():
    with pytest.raises(RuntimeError):
        seed_new_company_move_options(company())


def test_provisioning_seeds_the_options():
    owner = User.objects.create_user(email="owner@example.com", password="pw-12345!x")
    workspace = provision_workspace(owner, "Acme Homes")
    assert plan_default_move_options(workspace.company) == []
    assert MoveReason.objects.filter(company=workspace.company).count() == 21


def test_a_company_added_in_the_admin_gets_the_options(client):
    client.force_login(User.objects.create_superuser(email="root@example.com", password="pw-12345!x"))
    response = client.post(reverse("admin:accounts_company_add"), {
        "name": "Acme Homes", "slug": "acme", "status": "trial", "timezone": "UTC",
    })
    assert response.status_code == 302, response.content[:500]
    assert plan_default_move_options(Company.objects.get(slug="acme")) == []


def test_the_admin_uses_the_shared_helper():
    assert accounts_admin.ensure_default_move_options is defaults.ensure_default_move_options


def test_backfill_command_dry_run_then_apply():
    c = company()
    out = StringIO()
    call_command("seed_default_move_options", stdout=out)
    assert "Dry run" in out.getvalue() and f"= {TOTAL} option(s) to create" in out.getvalue()
    assert not MoveReason.objects.filter(company=c).exists()
    out = StringIO()
    call_command("seed_default_move_options", "--company", "alpha", "--apply", stdout=out)
    assert f"= {TOTAL} option(s) created" in out.getvalue()
    out = StringIO()
    call_command("seed_default_move_options", "--apply", stdout=out)
    assert "nothing missing" in out.getvalue() and "= 0 option(s) created" in out.getvalue()


def test_backfill_unknown_company():
    with pytest.raises(CommandError):
        call_command("seed_default_move_options", "--company", "nope", stdout=StringIO())
