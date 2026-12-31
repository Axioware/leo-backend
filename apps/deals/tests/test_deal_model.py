"""
Stage D2.2c-2 Phase 1: deal integrity at the model level (SQLite).

Covers the checks Django declares on both engines: status / timestamp consistency, field
applicability by the deal type's stable key, non-negative amounts, the partial unique index (one
open deal per lead; historical deals allowed), the cross-company refusal in ``save()``, the ORM
deletion guard and the copied ``deal_type_key``. The composite foreign keys and the
``deals_deal_guard`` trigger are PostgreSQL's (``tests/pg/test_pg_deals.py``).
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership, User
from apps.deal_settings.defaults import ensure_default_deal_types
from apps.deal_settings.models import DealType
from apps.deals.models import Deal, DealDeletionRefused
from apps.leads.models import Lead
from apps.pipelines.defaults import ensure_default_boards
from apps.pipelines.models import Stage

pytestmark = pytest.mark.django_db


def make_company(slug):
    c = Company.objects.create(name=slug.title(), slug=slug)
    ensure_default_boards(c)
    ensure_default_deal_types(c)
    return c


def make_lead(c, number=1):
    st = Stage.objects.select_related("board").get(company=c, board__key="active_leads", key="new_leads")
    return Lead.objects.create(company=c, number=number, board=st.board, stage=st, stage_entered_at=timezone.now())


def dtype(c, key):
    return DealType.objects.get(company=c, key=key)


@pytest.fixture
def s():
    a, b = make_company("alpha"), make_company("beta")
    user = User.objects.create_user(email="a@example.com", password="pw-12345!x")
    other = User.objects.create_user(email="b@example.com", password="pw-12345!x")
    return {
        "a": a, "b": b,
        "lead": make_lead(a), "lead_b": make_lead(b),
        "member": CompanyMembership.objects.create(company=a, user=user),
        "member_b": CompanyMembership.objects.create(company=b, user=other),
    }


def open_deal(s, key="cash", lead=None, **fields):
    lead = lead or s["lead"]
    return Deal.objects.create(lead=lead, deal_type=dtype(lead.company, key), **fields)


def refused(**fields):
    with pytest.raises(IntegrityError), transaction.atomic():
        Deal.objects.create(**fields)


# --- creation and the copied key ---------------------------------------------------------------

def test_a_deal_takes_its_company_from_the_lead_and_copies_the_type_key(s):
    deal = open_deal(s, "novation", contract_price=Decimal("150000.00"), projected_fee=Decimal("12000"),
                     contract_sent_on=date(2026, 12, 1), opened_by=s["member"])
    deal.refresh_from_db()
    assert deal.company_id == s["a"].pk
    assert deal.deal_type_key == "novation" and not deal.is_listing
    assert (deal.status, deal.version, deal.cancelled_at, deal.closed_at) == ("open", 1, None, None)
    assert list(s["lead"].deals.all()) == [deal]


def test_the_key_follows_the_type_even_if_set_by_hand(s):
    deal = Deal(lead=s["lead"], deal_type=dtype(s["a"], "cash"), deal_type_key="retail_listing")
    deal.save()
    assert Deal.objects.get(pk=deal.pk).deal_type_key == "cash"


def test_the_retail_listing_key_drives_listing_behaviour_not_the_label(s):
    DealType.objects.filter(company=s["a"], key="retail_listing").update(label="Listing (MLS)")
    DealType.objects.filter(company=s["a"], key="cash").update(label="Retail Listing")
    listing = open_deal(s, "retail_listing", listed_at=Decimal("300000"), listing_agreement_sent_on=date(2026, 12, 2))
    assert listing.is_listing
    with pytest.raises(IntegrityError), transaction.atomic():
        open_deal(s, "cash", lead=make_lead(s["a"], 2), listed_at=Decimal("1"))


def test_a_partial_save_of_the_type_also_writes_the_copied_key(s):
    deal = open_deal(s, "cash")
    deal.deal_type = dtype(s["a"], "novation")
    deal.save(update_fields=["deal_type"])
    stored = Deal.objects.get(pk=deal.pk)
    assert (stored.deal_type.key, stored.deal_type_key) == ("novation", "novation")
    deal.deal_type_id = dtype(s["a"], "creative").pk
    deal.save(update_fields=("deal_type_id", "version"))
    stored = Deal.objects.get(pk=deal.pk)
    assert (stored.deal_type.key, stored.deal_type_key) == ("creative", "creative")


def test_a_partial_save_without_the_type_leaves_the_key_alone(s):
    deal = open_deal(s, "cash")
    deal.projected_fee = Decimal("5")
    deal.save(update_fields=["projected_fee"])
    assert Deal.objects.get(pk=deal.pk).deal_type_key == "cash"


# --- cross-company -----------------------------------------------------------------------------

@pytest.mark.parametrize("relation", ["deal_type", "opened_by", "company"])
def test_save_refuses_a_relation_from_another_company(s, relation):
    fields = {"lead": s["lead"], "deal_type": dtype(s["a"], "cash")}
    if relation == "deal_type":
        fields["deal_type"] = dtype(s["b"], "cash")
    elif relation == "opened_by":
        fields["opened_by"] = s["member_b"]
    else:
        fields["company"] = s["b"]
    with pytest.raises(ValidationError) as err:
        Deal.objects.create(**fields)
    assert err.value.code == "cross_company"
    assert not Deal.objects.exists()


# --- status and timestamps ---------------------------------------------------------------------

@pytest.mark.parametrize("status, cancelled, closed", [
    ("open", True, False),
    ("open", False, True),
    ("cancelled", False, False),
    ("cancelled", True, True),
    ("closed", False, False),
    ("closed", True, True),
    ("reopened", False, False),
])
def test_status_and_timestamps_must_agree(s, status, cancelled, closed):
    now = timezone.now()
    refused(lead=s["lead"], deal_type=dtype(s["a"], "cash"), status=status,
            cancelled_at=now if cancelled else None, closed_at=now if closed else None)


def test_closing_timestamps_cannot_precede_opening(s):
    now = timezone.now()
    for field in ("cancelled_at", "closed_at"):
        status = "cancelled" if field == "cancelled_at" else "closed"
        refused(lead=s["lead"], deal_type=dtype(s["a"], "cash"), status=status, opened_at=now,
                **{field: now - timedelta(seconds=1)})


def test_valid_terminal_deals(s):
    now = timezone.now()
    cancelled = open_deal(s, status="cancelled", opened_at=now, cancelled_at=now)
    closed = open_deal(s, status="closed", opened_at=now, closed_at=now)
    assert {cancelled.status, closed.status} == {"cancelled", "closed"}


# --- field applicability -----------------------------------------------------------------------

@pytest.mark.parametrize("key, field, value", [
    ("retail_listing", "contract_price", Decimal("1")),
    ("retail_listing", "contract_sent_on", date(2026, 12, 1)),
    ("cash", "listed_at", Decimal("1")),
    ("cash", "listing_agreement_sent_on", date(2026, 12, 1)),
    ("novation", "listed_at", Decimal("1")),
])
def test_fields_that_do_not_apply_to_the_type_are_refused(s, key, field, value):
    refused(lead=s["lead"], deal_type=dtype(s["a"], key), **{field: value})


def test_fields_that_apply_to_each_type_are_accepted(s):
    listing = open_deal(s, "retail_listing", listed_at=Decimal("1"), listing_agreement_sent_on=date(2026, 12, 1),
                        projected_fee=Decimal("2"), scheduled_closing_date=date(2027, 1, 1))
    contract = open_deal(s, "cash", lead=make_lead(s["a"], 2), contract_price=Decimal("1"),
                         contract_sent_on=date(2026, 12, 1), projected_fee=Decimal("2"),
                         scheduled_closing_date=date(2027, 1, 1))
    assert listing.pk and contract.pk


@pytest.mark.parametrize("fields", [
    {"contract_price": Decimal("-0.01")},
    {"projected_fee": Decimal("-1")},
    {"version": 0},
])
def test_amounts_are_non_negative_and_version_positive(s, fields):
    refused(lead=s["lead"], deal_type=dtype(s["a"], "cash"), **fields)


def test_listed_at_is_non_negative(s):
    refused(lead=s["lead"], deal_type=dtype(s["a"], "retail_listing"), listed_at=Decimal("-1"))


# --- one open deal per lead --------------------------------------------------------------------

def test_a_lead_has_at_most_one_open_deal(s):
    open_deal(s)
    with pytest.raises(IntegrityError), transaction.atomic():
        open_deal(s, "novation")
    assert Deal.objects.filter(lead=s["lead"]).count() == 1


def test_historical_deals_do_not_block_a_new_open_one(s):
    now = timezone.now()
    open_deal(s, status="cancelled", opened_at=now, cancelled_at=now)
    open_deal(s, status="cancelled", opened_at=now, cancelled_at=now)
    open_deal(s, status="closed", opened_at=now, closed_at=now)
    current = open_deal(s, "novation")
    assert Deal.objects.filter(lead=s["lead"]).count() == 4
    assert list(Deal.objects.filter(lead=s["lead"], status="open")) == [current]


def test_cancelling_the_open_deal_frees_the_slot(s):
    deal = open_deal(s)
    deal.status, deal.cancelled_at = "cancelled", timezone.now()
    deal.save()
    assert open_deal(s, "novation").status == "open"


def test_other_leads_are_independent(s):
    open_deal(s)
    open_deal(s, lead=make_lead(s["a"], 2))
    open_deal(s, lead=s["lead_b"])
    assert Deal.objects.filter(status="open").count() == 3


# --- preservation ------------------------------------------------------------------------------

def test_deals_are_never_deleted(s):
    deal = open_deal(s)
    with pytest.raises(DealDeletionRefused):
        deal.delete()
    with pytest.raises(DealDeletionRefused):
        Deal.objects.all().delete()
    assert Deal.objects.filter(pk=deal.pk).exists()


def test_a_lead_with_a_deal_cannot_be_deleted(s):
    open_deal(s)
    from django.db.models import ProtectedError

    with pytest.raises(ProtectedError), transaction.atomic():
        Lead.objects.filter(pk=s["lead"].pk).delete()
