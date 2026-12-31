"""
Stage D2.3b-2: deal expenses on PostgreSQL (deals.0003).

* the composite foreign key ``deals_expense_company_deal_fk`` keeps an expense in its Deal's company;
* the checks (category, non-negative amount, positive version);
* the trigger ``deals_expense_guard``: an expense never moves to another Deal or company; its figures
  change and it can be deleted;
* deals.0003 reverses and reapplies while empty and refuses while an expense exists.

PostgreSQL only (``-m pg``); never run against a database other than the verified test database.
"""

import uuid
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.utils import timezone

from apps.access.tests.pg.pg_schema import fingerprint, guarded_migrate, pending_forward, planned, rows, table_names
from apps.deals.models import Deal, Expense

from .test_pg_deals import CHECK, FOREIGN_KEY, TRIGGER, dtype, execute, make_company, make_lead, refused, s  # noqa: F401


def a_deal(company, lead):
    return Deal.objects.create(lead=lead, deal_type=dtype(company, "cash"))


def raw_expense(company, deal, **fields):
    now = timezone.now()
    values = {"id": uuid.uuid4(), "created_at": now, "updated_at": now, "company_id": company.pk, "deal_id": deal.pk,
              "category": "rehab", "amount": Decimal("10"), "note": "", "version": 1, **fields}
    columns = ", ".join(f'"{k}"' for k in values)
    marks = ", ".join(["%s"] * len(values))
    return execute(f'INSERT INTO "deals_expense" ({columns}) VALUES ({marks})', list(values.values()))


def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


# --- structure ----------------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_the_composite_key_shape():
    assert rows(
        """
        SELECT r.relname, k.confmatchtype::text, k.condeferrable, k.confupdtype::text, k.confdeltype::text,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_class r ON r.oid = k.confrelid
        WHERE k.conname = 'deals_expense_company_deal_fk' AND k.contype = 'f' AND c.relname = 'deals_expense'
        """
    ) == [("deals_deal", "s", False, "a", "a", ["company_id", "deal_id"], ["company_id", "id"])]


@pytest.mark.pg
@pytest.mark.django_db
def test_an_expense_cannot_point_at_another_companys_deal(s):
    deal_b = a_deal(s["b"], s["lead_b"])
    refused(FOREIGN_KEY, "deals_expense_company_deal_fk", raw_expense(s["a"], deal_b))
    raw_expense(s["b"], deal_b)()  # its own company is fine
    assert Expense.objects.get().company_id == s["b"].pk


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("fields,constraint", [
    ({"category": "utilities"}, "deals_expense_category_valid"),
    ({"category": ""}, "deals_expense_category_valid"),
    ({"amount": Decimal("-0.01")}, "deals_expense_amount_non_negative"),
    ({"version": 0}, "deals_expense_version_positive"),
])
def test_checks(s, fields, constraint):
    refused(CHECK, constraint, raw_expense(s["a"], a_deal(s["a"], s["lead"]), **fields))


@pytest.mark.pg
@pytest.mark.django_db
def test_every_leo_category_and_a_zero_amount_are_accepted(s):
    deal = a_deal(s["a"], s["lead"])
    for key in ("rehab", "holding", "acquisition", "marketing", "dispo", "closing_costs", "commission",
                "buyer_credit", "seller_credit", "other"):
        raw_expense(s["a"], deal, category=key, amount=Decimal("0"))()
    assert Expense.objects.count() == 10


# --- the guard trigger --------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_an_expense_never_moves_but_its_figures_change_and_it_can_be_deleted(s):
    a = s["a"]
    deal = a_deal(a, s["lead"])
    other = a_deal(a, make_lead(a, 2))
    expense = Expense.objects.create(deal=deal, amount=Decimal("10"))
    update = lambda assignment, params=(): execute(  # noqa: E731
        f'UPDATE "deals_expense" SET {assignment} WHERE id = %s', [*params, expense.pk])
    cause = refused(TRIGGER, None, update("deal_id = %s", [other.pk]))
    assert "company and deal never change" in str(cause)
    refused(TRIGGER, None, update("company_id = %s", [s["b"].pk]))
    update("amount = 25, category = 'other', note = 'n', version = version + 1")()
    expense.refresh_from_db()
    assert (expense.amount, expense.category, expense.note, expense.version, expense.deal_id) == (
        Decimal("25.00"), "other", "n", 2, deal.pk)
    execute('DELETE FROM "deals_expense" WHERE id = %s', [expense.pk])()
    assert not Expense.objects.exists()


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("terminal", ["cancelled", "closed"])
def test_expenses_change_on_cancelled_and_closed_deals(s, terminal):
    a, now = s["a"], timezone.now()
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(a, "cash"), status=terminal, opened_at=now,
                               **{f"{terminal}_at": now})
    expense = Expense.objects.create(deal=deal, amount=Decimal("10"))
    Expense.objects.filter(pk=expense.pk).update(amount=Decimal("11"))
    Expense.objects.create(deal=deal, amount=Decimal("1"), category="commission")
    expense.delete()
    assert list(Expense.objects.values_list("amount", flat=True)) == [Decimal("1.00")]


@pytest.mark.pg
@pytest.mark.django_db
def test_a_deal_with_expenses_still_cannot_be_deleted(s):
    deal = a_deal(s["a"], s["lead"])
    Expense.objects.create(deal=deal, amount=Decimal("10"))
    refused(TRIGGER, None, execute('DELETE FROM "deals_deal" WHERE id = %s', [deal.pk]))
    assert Deal.objects.filter(pk=deal.pk).exists() and Expense.objects.count() == 1


# --- deals.0003 reverse --------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_deals_0003_reverses_and_reapplies_while_empty():
    assert not connection.in_atomic_block
    make_company("alpha")
    baseline = fingerprint()
    assert planned(("deals", "0002_deal_editing")) == [("deals.0003_expense", True)]
    try:
        output = guarded_migrate("deals", "0002")
        assert "Unapplying deals.0003_expense" in output
        assert "deals_expense" not in table_names()
        assert rows("SELECT count(*) FROM pg_proc WHERE proname = 'deals_expense_guard'") == [(0,)]
        assert applied("deals") == ["0001_initial", "0002_deal_editing"]
    finally:
        output = guarded_migrate()
    assert "Applying deals.0003_expense" in output
    assert fingerprint() == baseline and pending_forward() == []


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_deals_0003_reverse_is_refused_while_an_expense_exists():
    a = make_company("alpha")
    expense = Expense.objects.create(deal=a_deal(a, make_lead(a)), amount=Decimal("10"))
    before = fingerprint()
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("deals", "0002")
        assert "deals.0003" in str(refusal.value) and "1 expense(s) exist" in str(refusal.value)
        assert fingerprint() == before and "0003_expense" in applied("deals")
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert list(Expense.objects.values_list("pk", flat=True)) == [expense.pk]
