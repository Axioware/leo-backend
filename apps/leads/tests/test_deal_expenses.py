"""
Stage D2.3b-2: Deal expenses (``apps.leads.deal_expenses``) and the calculated Profit.

1. The model: ten categories in LEO's order, Rehab default, company isolation, deletable rows.
2. GET / POST leads/{id}/deals/{deal_id}/expenses/ and PATCH / DELETE .../expenses/{expense_id}/.
3. Validation, permissions, company isolation and wrong Deal / expense associations.
4. Open, cancelled and closed Deals.
5. Profit = revenue - total expenses; null without a revenue; recalculated on every read.
"""

import uuid
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.accounts.models import Company
from apps.deals.models import (
    DEFAULT_EXPENSE_CATEGORY, EXPENSE_CATEGORIES, EXPENSE_CATEGORY_KEYS, EXPENSE_NOTE_MAX, Deal, DealDeletionRefused,
    Expense,
)
from apps.leads import deal_expenses
from apps.leads.models import Lead, LeadEvent

from .conftest import api, lead_url, post_lead
from .test_handoff import dtype, h, handed_off  # noqa: F401  (h is a fixture)

LEO_CATEGORIES = [
    ("rehab", "Rehab"), ("holding", "Holding"), ("acquisition", "Acquisition"), ("marketing", "Marketing"),
    ("dispo", "Dispo"), ("closing_costs", "Closing costs"), ("commission", "Commission"),
    ("buyer_credit", "Buyer credit"), ("seller_credit", "Seller credit"), ("other", "Other"),
]

# --- helpers ---------------------------------------------------------------------------------


def list_url(s, deal, lead=None, company="c1"):
    return reverse("lead-deal-expenses", kwargs={
        "company_id": s[company].pk, "lead_id": lead or s["lead"], "deal_id": getattr(deal, "pk", deal),
    })


def item_url(s, deal, expense, lead=None, company="c1"):
    return reverse("lead-deal-expense", kwargs={
        "company_id": s[company].pk, "lead_id": lead or s["lead"], "deal_id": getattr(deal, "pk", deal),
        "expense_id": getattr(expense, "pk", expense),
    })


def add(s, deal, body, who="admin", **kw):
    return api(s, who).post(list_url(s, deal, **kw), body, format="json")


def edit(s, deal, expense, body, who="admin", **kw):
    return api(s, who).patch(item_url(s, deal, expense, **kw), body, format="json")


def remove(s, deal, expense, version, who="admin", **kw):
    url = item_url(s, deal, expense, **kw)
    return api(s, who).delete(url if version is None else f"{url}?expected_version={version}")


def listing(s, deal, who="admin", **kw):
    return api(s, who).get(list_url(s, deal, **kw))


def deal_json(res):
    return res.json()["current_deal"]


def set_revenue(deal, value):
    Deal.objects.filter(pk=deal.pk).update(revenue=None if value is None else Decimal(value))


def close(deal, status):
    Deal.objects.filter(pk=deal.pk).update(status=status, **{f"{status}_at": timezone.now()})


@pytest.fixture
def d(h):
    """A handed-off lead: its open Deal is ``s["deal"]``."""
    s = h
    handed_off(s)
    s["deal"] = Deal.objects.get(lead_id=s["lead"])
    return s


# --- 1. the model ----------------------------------------------------------------------------


def test_the_ten_categories_in_leo_order_with_rehab_the_default():
    assert EXPENSE_CATEGORIES == LEO_CATEGORIES
    assert EXPENSE_CATEGORY_KEYS == [k for k, _ in LEO_CATEGORIES]
    assert DEFAULT_EXPENSE_CATEGORY == "rehab"
    assert Expense._meta.get_field("category").default == "rehab"
    assert {f.name for f in Expense._meta.get_fields()} == {
        "id", "created_at", "updated_at", "company", "deal", "category", "amount", "note", "version",
    }  # no date, payee, paid status, attachment or stored percentage


def test_an_expense_takes_its_deals_company_and_refuses_another(d):
    s = d
    expense = Expense.objects.create(deal=s["deal"], amount=Decimal("10"))
    assert expense.company_id == s["c1"].pk and expense.category == "rehab" and expense.note == ""
    with pytest.raises(ValidationError):
        Expense.objects.create(company=s["c2"], deal=s["deal"], amount=Decimal("1"))


def test_expenses_are_deletable_but_deals_still_are_not(d):
    s = d
    expense = Expense.objects.create(deal=s["deal"], amount=Decimal("10"))
    expense.delete()
    assert not Expense.objects.exists()
    with pytest.raises(DealDeletionRefused):
        s["deal"].delete()


def test_profit_and_total_helpers():
    rows = [Expense(amount=Decimal("1.10")), Expense(amount=Decimal("2.25"))]
    assert deal_expenses.expenses_total([]) == Decimal("0.00")
    assert deal_expenses.expenses_total(rows) == Decimal("3.35")
    assert deal_expenses.profit(None, rows) is None
    assert deal_expenses.profit(None, []) is None
    assert deal_expenses.profit(Decimal("10"), []) == Decimal("10.00")
    assert deal_expenses.profit(Decimal("10"), rows) == Decimal("6.65")
    assert deal_expenses.profit(Decimal("1"), rows) == Decimal("-2.35")


# --- 2. add -----------------------------------------------------------------------------------


def test_add_defaults_to_rehab_and_returns_the_lead_detail(d):
    s = d
    res = add(s, s["deal"], {"amount": "1500.00"})
    assert res.status_code == 201, res.json()
    deal = deal_json(res)
    assert deal["id"] == str(s["deal"].pk)
    [row] = deal["expenses"]
    assert (row["category"], row["category_label"], row["amount"], row["note"], row["version"]) == (
        "rehab", "Rehab", "1500.00", "", 1)
    assert deal["expenses_total"] == "1500.00" and deal["profit"] is None
    assert Expense.objects.get().company_id == s["c1"].pk


@pytest.mark.parametrize("key,label", LEO_CATEGORIES)
def test_every_category_can_be_added(d, key, label):
    s = d
    res = add(s, s["deal"], {"category": key, "amount": "10", "note": f"{label} note"})
    assert res.status_code == 201, res.json()
    [row] = deal_json(res)["expenses"]
    assert (row["category"], row["category_label"], row["note"]) == (key, label, f"{label} note")


@pytest.mark.parametrize("body", [
    {"category": "utilities", "amount": "10"},
    {"category": "", "amount": "10"},
    {"category": None, "amount": "10"},
    {"amount": "-0.01"},
    {"amount": None},
    {"amount": "abc"},
    {"amount": "1.234"},
    {"amount": "1234567890123"},
    {"category": "rehab"},
    {"amount": "10", "note": "x" * (EXPENSE_NOTE_MAX + 1)},
])
def test_invalid_expenses_are_refused_and_nothing_is_saved(d, body):
    s = d
    res = add(s, s["deal"], body)
    assert res.status_code == 400 and res.json()["code"] == "invalid_request", res.json()
    assert not Expense.objects.exists()


def test_unknown_fields_are_refused(d):
    s = d
    for field in ("percentage", "paid", "expense_date", "payee", "deal", "company", "version"):
        res = add(s, s["deal"], {"amount": "1", field: "x"})
        assert res.status_code == 400 and res.json()["code"] == "unknown_field", field
    assert not Expense.objects.exists()


@pytest.mark.parametrize("amount,stored", [("0", "0.00"), ("0.5", "0.50"), ("123456789012.99", "123456789012.99")])
def test_amount_precision(d, amount, stored):
    s = d
    res = add(s, s["deal"], {"amount": amount})
    assert res.status_code == 201, res.json()
    assert deal_json(res)["expenses"][0]["amount"] == stored
    assert Expense.objects.get().amount == Decimal(stored)


def test_the_note_is_optional_and_null_means_none(d):
    s = d
    assert add(s, s["deal"], {"amount": "1", "note": None}).status_code == 201
    assert add(s, s["deal"], {"amount": "2", "note": ""}).status_code == 201
    res = add(s, s["deal"], {"amount": "3", "note": "x" * EXPENSE_NOTE_MAX})
    assert res.status_code == 201
    assert [e.note for e in Expense.objects.order_by("amount")] == ["", "", "x" * EXPENSE_NOTE_MAX]


def test_the_service_refuses_what_the_serializer_would(d):
    s = d
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective

    admin = s["admin"]
    call = lambda values: deal_expenses.add_expense(  # noqa: E731
        Actor.api(admin), admin.company_id, get_effective(admin), s["lead"], s["deal"].pk, values)
    for values, code in (({"category": "rehab"}, "expense_invalid"),
                         ({"amount": Decimal("-1")}, "expense_invalid"),
                         ({"amount": Decimal("1"), "category": "bogus"}, "expense_invalid"),
                         ({"amount": Decimal("1"), "note": "x" * (EXPENSE_NOTE_MAX + 1)}, "expense_invalid"),
                         ({"amount": Decimal("1"), "paid": True}, "unknown_field")):
        with pytest.raises(Exception) as caught:
            call(values)
        assert getattr(caught.value, "code", None) == code, values
    assert not Expense.objects.exists()


# --- list --------------------------------------------------------------------------------------


def test_list_in_the_order_added_with_total_and_profit(d):
    s = d
    set_revenue(s["deal"], "20000")
    for amount in ("100.00", "250.50", "49.50"):
        assert add(s, s["deal"], {"amount": amount, "category": "marketing"}).status_code == 201
    res = listing(s, s["deal"])
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["deal"] == str(s["deal"].pk)
    assert [e["amount"] for e in body["expenses"]] == ["100.00", "250.50", "49.50"]
    assert body["expenses_total"] == "400.00" and body["profit"] == "19600.00"


def test_a_user_and_a_read_only_member_may_list(d):
    s = d
    add(s, s["deal"], {"amount": "5"})
    assert listing(s, s["deal"], who="user").status_code == 200
    res = listing(s, s["deal"], who="ro")
    assert res.status_code == 200 and res.json()["expenses_total"] == "5.00"


def test_list_refuses_another_leads_deal_and_other_companies(d):
    s = d
    other_lead = post_lead(s, "admin", first_name="Other").json()["id"]
    assert listing(s, s["deal"], lead=other_lead).json()["code"] == "deal_not_found"
    assert listing(s, uuid.uuid4()).status_code == 404
    res = api(s, "other").get(list_url(s, s["deal"], company="c2"))
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


def test_a_historical_deal_is_listable(d):
    s = d
    old = s["deal"]
    Expense.objects.create(deal=old, amount=Decimal("8"))
    close(old, "cancelled")
    new = Deal.objects.create(lead=Lead.objects.get(pk=s["lead"]), deal_type=dtype(s, "cash"))
    res = listing(s, old)
    assert res.status_code == 200 and res.json()["expenses_total"] == "8.00"
    assert listing(s, new).json()["expenses"] == []


# --- edit ---------------------------------------------------------------------------------------


def test_edit_category_amount_and_note(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    res = edit(s, s["deal"], expense, {"expected_version": 1, "category": "closing_costs", "amount": "2400.00",
                                        "note": "2% of contract"})
    assert res.status_code == 200, res.json()
    [row] = deal_json(res)["expenses"]
    assert (row["category"], row["amount"], row["note"], row["version"]) == (
        "closing_costs", "2400.00", "2% of contract", 2)
    res = edit(s, s["deal"], expense, {"expected_version": 2, "note": None})
    assert deal_json(res)["expenses"][0]["note"] == "" and Expense.objects.get().version == 3


def test_an_unchanged_edit_changes_nothing(d):
    s = d
    add(s, s["deal"], {"amount": "100", "category": "dispo"})
    expense = Expense.objects.get()
    res = edit(s, s["deal"], expense, {"expected_version": 1, "amount": "100.00", "category": "dispo"})
    assert res.status_code == 200 and Expense.objects.get().version == 1


def test_a_stale_expense_version_is_refused(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    assert edit(s, s["deal"], expense, {"expected_version": 1, "amount": "150"}).status_code == 200
    res = edit(s, s["deal"], expense, {"expected_version": 1, "amount": "999"})
    assert res.status_code == 409, res.json()
    assert res.json()["code"] == "expense_version_conflict" and res.json()["current_version"] == 2
    assert Expense.objects.get().amount == Decimal("150.00")


@pytest.mark.parametrize("body", [
    {"amount": "1"},  # no expected_version
    {"expected_version": 1, "amount": None},
    {"expected_version": 1, "amount": "-5"},
    {"expected_version": 1, "category": "taxes"},
    {"expected_version": 0, "amount": "1"},
])
def test_invalid_edits_are_refused(d, body):
    s = d
    add(s, s["deal"], {"amount": "100"})
    res = edit(s, s["deal"], Expense.objects.get(), body)
    assert res.status_code == 400 and res.json()["code"] == "invalid_request", res.json()
    assert Expense.objects.get().amount == Decimal("100.00") and Expense.objects.get().version == 1


def test_edit_refuses_unknown_fields(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    res = edit(s, s["deal"], Expense.objects.get(), {"expected_version": 1, "percentage": "2"})
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"


def test_an_expense_of_another_deal_or_lead_is_not_found(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    other_lead = Lead.objects.get(pk=post_lead(s, "admin", first_name="Other").json()["id"])
    other_deal = Deal.objects.create(lead=other_lead, deal_type=dtype(s, "cash"))
    foreign = Expense.objects.create(deal=other_deal, amount=Decimal("3"))
    # the other lead's expense through this lead's deal
    res = edit(s, s["deal"], foreign, {"expected_version": 1, "amount": "1"})
    assert res.status_code == 404 and res.json()["code"] == "expense_not_found"
    assert remove(s, s["deal"], foreign, 1).json()["code"] == "expense_not_found"
    # this expense through the other lead's deal (this lead's deal is not the other lead's)
    res = edit(s, other_deal, expense, {"expected_version": 1, "amount": "1"})
    assert res.status_code == 404 and res.json()["code"] == "deal_not_found"
    res = edit(s, other_deal, expense, {"expected_version": 1, "amount": "1"}, lead=other_lead.pk)
    assert res.status_code == 404 and res.json()["code"] == "expense_not_found"
    assert edit(s, s["deal"], uuid.uuid4(), {"expected_version": 1, "amount": "1"}).status_code == 404
    assert Expense.objects.get(pk=expense.pk).amount == Decimal("100.00")
    assert Expense.objects.get(pk=foreign.pk).amount == Decimal("3.00")


# --- delete -------------------------------------------------------------------------------------


def test_delete(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    add(s, s["deal"], {"amount": "50"})
    first = Expense.objects.order_by("created_at", "id").first()
    res = remove(s, s["deal"], first, 1)
    assert res.status_code == 200, res.json()
    assert [e["amount"] for e in deal_json(res)["expenses"]] == ["50.00"]
    assert deal_json(res)["expenses_total"] == "50.00"
    assert remove(s, s["deal"], first, 1).json()["code"] == "expense_not_found"


def test_delete_needs_the_current_version(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    res = remove(s, s["deal"], expense, None)
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    edit(s, s["deal"], expense, {"expected_version": 1, "amount": "5"})
    res = remove(s, s["deal"], expense, 1)
    assert res.status_code == 409 and res.json()["code"] == "expense_version_conflict"
    assert Expense.objects.filter(pk=expense.pk).exists()


# --- 3. permissions and isolation ------------------------------------------------------------------


def test_read_only_members_and_other_companies_cannot_change_expenses(d):
    s = d
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    assert add(s, s["deal"], {"amount": "1"}, who="ro").status_code == 403
    assert edit(s, s["deal"], expense, {"expected_version": 1, "amount": "1"}, who="ro").status_code == 403
    assert remove(s, s["deal"], expense, 1, who="ro").status_code == 403
    assert add(s, s["deal"], {"amount": "1"}, who="other").status_code in (403, 404)
    res = api(s, "other").post(list_url(s, s["deal"], company="c2"), {"amount": "1"}, format="json")
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    res = api(s, "other").patch(item_url(s, s["deal"], expense, company="c2"), {"expected_version": 1, "amount": "1"},
                                format="json")
    assert res.status_code == 404
    res = api(s, "other").delete(item_url(s, s["deal"], expense, company="c2") + "?expected_version=1")
    assert res.status_code == 404
    assert Expense.objects.count() == 1 and Expense.objects.get().amount == Decimal("100.00")


def test_a_user_with_leads_edit_may_change_expenses(d):
    s = d
    res = add(s, s["deal"], {"amount": "1"}, who="user")
    assert res.status_code == 201, res.json()
    expense = Expense.objects.get()
    assert edit(s, s["deal"], expense, {"expected_version": 1, "amount": "2"}, who="user").status_code == 200
    assert remove(s, s["deal"], expense, 2, who="user").status_code == 200


def test_a_suspended_company_is_refused(d):
    s = d
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert add(s, s["deal"], {"amount": "1"}).status_code == 403
    assert not Expense.objects.exists()


def test_a_lead_without_a_deal_has_no_expenses_to_change(h):
    s = h
    res = add(s, uuid.uuid4(), {"amount": "1"})
    assert res.status_code == 404 and res.json()["code"] == "deal_not_found"


def test_only_the_current_deal_can_be_changed(d):
    s = d
    old = s["deal"]
    Expense.objects.create(deal=old, amount=Decimal("8"))
    expense = Expense.objects.get()
    close(old, "cancelled")
    Deal.objects.create(lead=Lead.objects.get(pk=s["lead"]), deal_type=dtype(s, "cash"))
    for res in (add(s, old, {"amount": "1"}), edit(s, old, expense, {"expected_version": 1, "amount": "1"}),
                remove(s, old, expense, 1)):
        assert res.status_code == 409 and res.json()["code"] == "deal_not_current", res.json()
    assert Expense.objects.get().amount == Decimal("8.00")


def test_expense_changes_leave_the_deal_and_lead_versions_and_the_timeline_alone(d):
    s = d
    lead_version = Lead.objects.get(pk=s["lead"]).version
    events = LeadEvent.objects.filter(lead_id=s["lead"]).count()
    add(s, s["deal"], {"amount": "100"})
    expense = Expense.objects.get()
    edit(s, s["deal"], expense, {"expected_version": 1, "amount": "5"})
    remove(s, s["deal"], expense, 2)
    deal = Deal.objects.get(pk=s["deal"].pk)
    assert deal.version == 1 and Lead.objects.get(pk=s["lead"]).version == lead_version
    assert LeadEvent.objects.filter(lead_id=s["lead"]).count() == events  # expense activity is deferred


# --- 4. cancelled and closed deals -----------------------------------------------------------------


@pytest.mark.parametrize("status", ["cancelled", "closed"])
def test_expenses_stay_editable_on_cancelled_and_closed_deals(d, status):
    s = d
    add(s, s["deal"], {"amount": "100"})
    close(s["deal"], status)
    expense = Expense.objects.get()
    res = add(s, s["deal"], {"amount": "25", "category": "commission"})
    assert res.status_code == 201, res.json()
    assert deal_json(res)["status"] == status and len(deal_json(res)["expenses"]) == 2
    assert edit(s, s["deal"], expense, {"expected_version": 1, "amount": "75"}).status_code == 200
    res = remove(s, s["deal"], expense, 2)
    assert res.status_code == 200 and deal_json(res)["expenses_total"] == "25.00"
    assert listing(s, s["deal"]).json()["expenses_total"] == "25.00"
    assert Deal.objects.get(pk=s["deal"].pk).status == status


def test_a_cancelled_gate_keeps_the_expenses(d):
    from .test_handoff import cancelled_form, post, stage

    s = d
    add(s, s["deal"], {"amount": "100"})
    res = post(s, "admin", stage(s, "canceled_and_stuck", "cancelled"), Lead.objects.get(pk=s["lead"]).version,
               cancelled_form(s))
    assert res.status_code == 200, res.json()
    detail = api(s, "admin").get(lead_url(s, s["lead"])).json()["current_deal"]
    assert detail["status"] == "cancelled" and detail["expenses_total"] == "100.00"


# --- 5. Profit ----------------------------------------------------------------------------------


def current(s):
    return api(s, "admin").get(lead_url(s, s["lead"])).json()["current_deal"]


def test_profit_is_null_without_revenue_even_with_expenses(d):
    s = d
    assert current(s)["profit"] is None and current(s)["expenses_total"] == "0.00"
    add(s, s["deal"], {"amount": "500"})
    assert current(s)["profit"] is None and current(s)["expenses_total"] == "500.00"


def test_profit_with_revenue_and_no_expenses(d):
    s = d
    set_revenue(s["deal"], "15000")
    assert current(s)["profit"] == "15000.00" and current(s)["expenses"] == []


def test_profit_with_revenue_and_several_expenses(d):
    s = d
    set_revenue(s["deal"], "15000")
    for category, amount in (("rehab", "1200.00"), ("closing_costs", "2400.00"), ("commission", "999.99")):
        add(s, s["deal"], {"category": category, "amount": amount})
    deal = current(s)
    assert deal["expenses_total"] == "4599.99" and deal["profit"] == "10400.01"


def test_profit_follows_adding_editing_and_deleting(d):
    s = d
    set_revenue(s["deal"], "10000")
    res = add(s, s["deal"], {"amount": "1000"})
    assert deal_json(res)["profit"] == "9000.00"
    expense = Expense.objects.get()
    res = edit(s, s["deal"], expense, {"expected_version": 1, "amount": "2500"})
    assert deal_json(res)["profit"] == "7500.00"
    res = add(s, s["deal"], {"amount": "500"})
    assert deal_json(res)["profit"] == "7000.00"
    res = remove(s, s["deal"], expense, 2)
    assert deal_json(res)["profit"] == "9500.00"
    assert listing(s, s["deal"]).json()["profit"] == "9500.00"


def test_profit_follows_revenue_edits_and_may_be_negative(d):
    s = d
    add(s, s["deal"], {"amount": "3000"})
    res = api(s, "admin").patch(reverse("lead-deal", kwargs={
        "company_id": s["c1"].pk, "lead_id": s["lead"], "deal_id": s["deal"].pk}),
        {"expected_version": 1, "revenue": "2000"}, format="json")
    assert res.status_code == 200 and deal_json(res)["profit"] == "-1000.00"
    res = api(s, "admin").patch(reverse("lead-deal", kwargs={
        "company_id": s["c1"].pk, "lead_id": s["lead"], "deal_id": s["deal"].pk}),
        {"expected_version": 2, "revenue": None}, format="json")
    assert deal_json(res)["profit"] is None


def test_profit_is_not_stored_or_writable(d):
    s = d
    assert "profit" not in {f.name for f in Deal._meta.get_fields()}
    res = api(s, "admin").patch(reverse("lead-deal", kwargs={
        "company_id": s["c1"].pk, "lead_id": s["lead"], "deal_id": s["deal"].pk}),
        {"expected_version": 1, "profit": "5"}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"


# --- OpenAPI ------------------------------------------------------------------------------------


def test_the_schema_documents_the_expense_endpoints():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    create = components["ExpenseCreateRequest"]["properties"] if "ExpenseCreateRequest" in components \
        else components["ExpenseCreate"]["properties"]
    ref = create["category"].get("$ref") or create["category"].get("allOf", [{}])[0].get("$ref")
    enum = components[ref.rsplit("/", 1)[1]]["enum"] if ref else create["category"]["enum"]
    assert enum == EXPENSE_CATEGORY_KEYS
    assert create["category"].get("default") == "rehab"
    assert {"expenses", "expenses_total", "profit"} <= set(components["CurrentDeal"]["properties"])
    paths = schema["paths"]
    assert any(p.endswith("/expenses/") for p in paths) and any(p.endswith("/expenses/{expense_id}/") for p in paths)
