"""
Stage D2.2c-3 H1: the read side of the Under Contract hand-off.

1. GET move-forms/ publishes the Under Contract ``deal_type`` field: required, the company's enabled
   and not removed deal types in position order, with stable ids and keys. The gate stays
   unsupported: moves into Under Contract are still refused ``move_form_unavailable``.
2. LeadDetail ``current_deal``: the lead's open Deal (design §4), or null. From D2.3b-1 [LEO] a
   cancelled or closed Deal stays current when the lead has no open one (the latest is shown).
   Company isolation, a flat query count and the OpenAPI schema.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.deal_settings import deal_types as dt
from apps.deal_settings.defaults import DEAL_TYPES, ensure_default_deal_types, ensure_default_move_options
from apps.deal_settings.models import DealType
from apps.deals.models import Deal, Expense
from apps.leads import gates
from apps.leads.models import Lead
from apps.leads.serializers import LeadDetailSerializer, current_deal_of
from apps.pipelines.models import Stage

from .conftest import api, lead_url, post_lead

pytestmark = pytest.mark.django_db

CURRENT_DEAL_FIELDS = {
    "id", "deal_type", "status", "contract_price", "listed_at", "projected_fee", "scheduled_closing_date",
    "contract_sent_on", "listing_agreement_sent_on", "opened_at",
    # D2.3b-1
    "buyer_price", "revenue", "under_contract_on", "cancelled_at", "closed_at", "version", "under_mao",
    # D2.3b-2
    "expenses", "expenses_total", "profit",
}


@pytest.fixture
def h1(crm):
    s = crm
    s["admin2"] = s["member"](s["c2"], "admin2@example.com", "admin")
    for key in ("c1", "c2"):
        ensure_default_move_options(s[key])
        ensure_default_deal_types(s[key])
    s["lead"] = Lead.objects.get(pk=post_lead(s, "admin", first_name="Ann").json()["id"])
    s["lead2"] = Lead.objects.get(pk=post_lead(s, "admin2", company="c2", first_name="Bea").json()["id"])
    return s


def forms_url(s, company="c1"):
    return reverse("move-forms", kwargs={"company_id": s[company].pk})


def deal_type_field(s, who="admin", company="c1"):
    res = api(s, who).get(forms_url(s, company))
    assert res.status_code == 200, res.content
    gate = next(g for g in res.json()["gates"] if g["key"] == "under_contract")
    return gate, next(f for f in gate["form"]["fields"] if f["name"] == "deal_type")


def dtype(company, key):
    return DealType.objects.get(company=company, key=key)


def open_deal(lead, key="cash", **fields):
    return Deal.objects.create(lead=lead, deal_type=dtype(lead.company, key), **fields)


def detail(s, lead, who="admin", company="c1"):
    res = api(s, who).get(lead_url(s, lead, company))
    assert res.status_code == 200, res.content
    return res.json()


# --- 1. the Under Contract deal_type field ----------------------------------------------------


def test_the_deal_type_field_is_required_and_lists_every_default_in_order(h1):
    gate, field = deal_type_field(h1)
    assert gate["form"]["fields"][0]["name"] == "deal_type"  # H3 publishes the rest of the form after it
    assert (field["type"], field["required"]) == ("choice", "yes")
    assert field["required_when"] is None and field["otherwise_required"] is None and field["depends_on"] is None
    assert [(o["key"], o["label"]) for o in field["options"]] == list(DEAL_TYPES)
    assert [o["position"] for o in field["options"]] == list(range(10))
    assert [o["key"] for o in field["options"]][-2:] == [dt.CASH_MLS, dt.PENDING_ON_HOLD_FUTURE]


def test_each_option_carries_the_stable_id_and_key(h1):
    _, field = deal_type_field(h1)
    rows = {t.key: t for t in DealType.objects.filter(company=h1["c1"])}
    for o in field["options"]:
        assert set(o) == {"id", "key", "label", "parent_id", "requires_note", "requires_reason", "position",
                          "contract_fields", "listing_fields"}  # H3: the variant flags
        assert o["id"] == str(rows[o["key"]].pk)
        assert o["parent_id"] is None and o["requires_note"] is False and o["requires_reason"] is False


def test_a_renamed_type_keeps_its_id_and_key(h1):
    before = {o["key"]: o["id"] for o in deal_type_field(h1)[1]["options"]}
    DealType.objects.filter(company=h1["c1"], key=dt.CASH_MLS).update(label="MLS Cash")
    after = {o["key"]: (o["id"], o["label"]) for o in deal_type_field(h1)[1]["options"]}
    assert after[dt.CASH_MLS] == (before[dt.CASH_MLS], "MLS Cash")


def test_disabled_and_removed_types_are_never_offered(h1):
    c = h1["c1"]
    DealType.objects.filter(company=c, key=dt.CASH_MLS).update(is_enabled=False)
    custom = DealType.objects.create(company=c, key="subject_to", label="Subject To", position=10)
    custom.removed_at = timezone.now()
    custom.save()
    keys = [o["key"] for o in deal_type_field(h1)[1]["options"]]
    assert dt.CASH_MLS not in keys and "subject_to" not in keys
    assert dt.PENDING_ON_HOLD_FUTURE in keys and len(keys) == 9


def test_options_follow_the_configured_position(h1):
    c = h1["c1"]
    DealType.objects.filter(company=c, key=dt.PENDING_ON_HOLD_FUTURE).update(position=0)
    DealType.objects.filter(company=c, key=dt.NOVATION).update(position=3)
    options = deal_type_field(h1)[1]["options"]
    assert options[0]["key"] == dt.PENDING_ON_HOLD_FUTURE
    assert [o["position"] for o in options] == sorted(o["position"] for o in options)
    # A position tie (Novation and Wholetail at 3) falls back to the label.
    tied = [o["key"] for o in options if o["position"] == 3]
    assert tied == [dt.NOVATION, dt.WHOLETAIL]


def test_options_are_the_requesting_company_s_own(h1):
    DealType.objects.filter(company=h1["c2"], key=dt.CASH).update(label="Beta Cash")
    DealType.objects.create(company=h1["c2"], key="beta_only", label="Beta Only", position=20)
    a = {o["key"]: o for o in deal_type_field(h1)[1]["options"]}
    b = {o["key"]: o for o in deal_type_field(h1, "admin2", "c2")[1]["options"]}
    assert "beta_only" not in a and "beta_only" in b
    assert a[dt.CASH]["label"] == "Cash" and b[dt.CASH]["label"] == "Beta Cash"
    assert not {o["id"] for o in a.values()} & {o["id"] for o in b.values()}


def test_a_company_with_no_deal_types_gets_an_empty_option_list(crm):
    ensure_default_move_options(crm["c1"])
    assert not DealType.objects.filter(company=crm["c1"]).exists()
    _, field = deal_type_field(crm)
    assert field["options"] == []


def test_since_h3_the_gate_is_supported_and_a_move_without_the_form_is_refused(h1):
    gate, _ = deal_type_field(h1)
    assert gate["supported"] is True and gate["refusal_code"] is None  # D2.2c-3 H3
    assert gates.UNDER_CONTRACT.supported is True
    s, lead = h1, h1["lead"]
    target = Stage.objects.get(company=s["c1"], board__key="under_contract", key="under_contract")
    move = reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead.pk})
    res = api(s, "admin").post(move, {"board": str(target.board_id), "stage": str(target.pk),
                                      "expected_version": lead.version}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "move_form_required", res.content
    assert res.json()["gate"]["key"] == "under_contract"
    lead.refresh_from_db()
    assert lead.stage_id != target.pk and not Deal.objects.filter(lead=lead).exists()


def test_move_form_query_count_is_flat_in_the_number_of_deal_types(h1, django_assert_max_num_queries):
    client = api(h1, "admin")
    with CaptureQueriesContext(connection) as small:
        client.get(forms_url(h1))
    for i in range(25):
        DealType.objects.create(company=h1["c1"], key=f"extra_{i}", label=f"Extra {i}", position=30 + i)
    with CaptureQueriesContext(connection) as large:
        assert client.get(forms_url(h1)).status_code == 200
    assert len(small) == len(large) <= 12, (len(small), len(large))


# --- 2. LeadDetail.current_deal ---------------------------------------------------------------


def test_current_deal_is_null_without_a_deal(h1):
    body = detail(h1, h1["lead"])
    assert "current_deal" in body and body["current_deal"] is None


def test_current_deal_shows_the_open_contract_deal(h1):
    deal = open_deal(h1["lead"], dt.NOVATION, contract_price=Decimal("150000"), projected_fee=Decimal("12000.50"),
                     scheduled_closing_date=date(2027, 2, 1), contract_sent_on=date(2026, 12, 20),
                     opened_by=h1["admin"])
    got = detail(h1, h1["lead"])["current_deal"]
    assert set(got) == CURRENT_DEAL_FIELDS
    t = dtype(h1["c1"], dt.NOVATION)
    assert got["id"] == str(deal.pk) and got["status"] == "open"
    assert got["deal_type"] == {"id": str(t.pk), "key": "novation", "label": "Novation"}
    assert (got["contract_price"], got["projected_fee"]) == ("150000.00", "12000.50")
    assert (got["scheduled_closing_date"], got["contract_sent_on"]) == ("2027-02-01", "2026-12-20")
    assert got["listed_at"] is None and got["listing_agreement_sent_on"] is None
    assert got["opened_at"]


def test_current_deal_shows_the_open_listing_deal(h1):
    open_deal(h1["lead"], dt.RETAIL_LISTING, listed_at=Decimal("320000"), listing_agreement_sent_on=date(2026, 12, 2))
    got = detail(h1, h1["lead"])["current_deal"]
    assert got["deal_type"]["key"] == "retail_listing"
    assert (got["listed_at"], got["listing_agreement_sent_on"]) == ("320000.00", "2026-12-02")
    assert got["contract_price"] is None and got["contract_sent_on"] is None


@pytest.mark.parametrize("key", [dt.CASH_MLS, dt.PENDING_ON_HOLD_FUTURE])
def test_current_deal_works_with_the_new_types(h1, key):
    open_deal(h1["lead"], key, contract_price=Decimal("1"))
    got = detail(h1, h1["lead"])["current_deal"]
    assert got["deal_type"]["key"] == key and got["contract_price"] == "1.00"


def test_the_type_label_is_live_and_the_key_is_stable(h1):
    open_deal(h1["lead"], dt.CASH)
    DealType.objects.filter(company=h1["c1"], key=dt.CASH).update(label="Cash Deal", is_enabled=False)
    got = detail(h1, h1["lead"])["current_deal"]["deal_type"]
    assert (got["key"], got["label"]) == ("cash", "Cash Deal")  # a disabled type still describes its Deal


@pytest.mark.parametrize("status,stamp", [("cancelled", "cancelled_at"), ("closed", "closed_at")])
def test_cancelled_and_closed_deals_stay_current(h1, status, stamp):
    """D2.3b-1 [LEO]: the latest Deal stays visible whatever its status (it was hidden before)."""
    deal = open_deal(h1["lead"], dt.CASH)
    Deal.objects.filter(pk=deal.pk).update(status=status, **{stamp: timezone.now()})
    got = detail(h1, h1["lead"])["current_deal"]
    assert got["id"] == str(deal.pk) and got["status"] == status and got[stamp] is not None


@pytest.mark.parametrize("status,stamp", [("cancelled", "cancelled_at"), ("closed", "closed_at")])
def test_the_open_deal_is_current_beside_historical_ones(h1, status, stamp):
    old = open_deal(h1["lead"], dt.CASH)
    Deal.objects.filter(pk=old.pk).update(status=status, **{stamp: timezone.now()})
    new = open_deal(h1["lead"], dt.JV)
    got = detail(h1, h1["lead"])["current_deal"]
    assert got["id"] == str(new.pk) and got["deal_type"]["key"] == "jv" and got["status"] == "open"


def test_current_deal_is_on_every_lead_detail_response(h1):
    open_deal(h1["lead"], dt.CASH)
    s, lead = h1, h1["lead"]
    res = api(s, "admin").patch(lead_url(s, lead), {"expected_version": lead.version, "temperature": "hot"}, format="json")
    assert res.status_code == 200, res.content
    assert res.json()["current_deal"]["deal_type"]["key"] == "cash"


def test_company_isolation(h1):
    deal2 = open_deal(h1["lead2"], dt.CASH)
    assert detail(h1, h1["lead"])["current_deal"] is None
    assert detail(h1, h1["lead2"], "admin2", "c2")["current_deal"]["id"] == str(deal2.pk)
    assert api(h1, "admin").get(lead_url(h1, h1["lead2"], "c1")).status_code == 404
    assert api(h1, "admin").get(lead_url(h1, h1["lead2"], "c2")).status_code in (403, 404)


def test_a_deal_of_another_company_is_never_reported_as_current(h1):
    """Defence in depth: the composite FK makes this unwritable on PostgreSQL; the reader checks too."""
    lead = h1["lead"]
    foreign = Deal(lead=lead, deal_type=dtype(h1["c1"], dt.CASH))
    foreign.company_id, foreign.status = h1["c2"].pk, "open"
    lead.deal_list = [foreign]
    assert current_deal_of(lead) is None
    assert LeadDetailSerializer().get_current_deal(lead) is None


def test_the_reader_picks_the_latest_historical_deal_when_none_is_open(h1):
    """D2.3b-1: without an open Deal the most recently opened one is current, never an older one."""
    lead = h1["lead"]
    start = timezone.now()
    older = open_deal(lead, dt.CASH)
    Deal.objects.filter(pk=older.pk).update(status="closed", opened_at=start, closed_at=start)
    newer = open_deal(lead, dt.JV)
    later = start + timezone.timedelta(days=1)
    Deal.objects.filter(pk=newer.pk).update(status="cancelled", opened_at=later, cancelled_at=later)
    lead.deal_list = list(Deal.objects.filter(lead=lead).order_by("opened_at").select_related("deal_type"))
    assert current_deal_of(lead).pk == newer.pk
    lead.deal_list.reverse()  # the input order does not matter
    assert current_deal_of(lead).pk == newer.pk
    assert detail(h1, lead)["current_deal"]["id"] == str(newer.pk)


def test_the_detail_prefetch_fetches_every_deal_and_the_open_one_is_current(h1):
    from apps.leads.views import _detail

    lead = h1["lead"]
    old = open_deal(lead, dt.CASH)
    Deal.objects.filter(pk=old.pk).update(status="closed", closed_at=timezone.now())
    new = open_deal(lead, dt.JV)
    fetched = _detail(Lead.objects.filter(pk=lead.pk)).get()
    assert {d.pk for d in fetched.deal_list} == {old.pk, new.pk}
    assert current_deal_of(fetched).pk == new.pk  # an open Deal always wins over history


def test_without_the_prefetch_the_reader_queries_the_open_deal_once(h1, django_assert_num_queries):
    lead = h1["lead"]
    old = open_deal(lead, dt.CASH)
    Deal.objects.filter(pk=old.pk).update(status="cancelled", cancelled_at=timezone.now())
    new = open_deal(lead, dt.NOVATION)
    fresh = Lead.objects.get(pk=lead.pk)
    with django_assert_num_queries(1):
        deal = current_deal_of(fresh)
        assert (deal.pk, deal.deal_type.key) == (new.pk, "novation")


def test_read_only_members_see_current_deal(h1):
    open_deal(h1["lead"], dt.CASH)
    assert detail(h1, h1["lead"], "ro")["current_deal"]["deal_type"]["key"] == "cash"


def test_creating_or_reading_never_creates_a_deal(h1):
    detail(h1, h1["lead"])
    api(h1, "admin").get(forms_url(h1))
    assert not Deal.objects.exists()


def test_detail_query_count_has_one_query_for_current_deal_and_is_flat(h1, django_assert_num_queries):
    s, lead = h1, h1["lead"]
    with CaptureQueriesContext(connection) as none:
        detail(s, lead)
    old = open_deal(lead, dt.CASH)
    Deal.objects.filter(pk=old.pk).update(status="cancelled", cancelled_at=timezone.now())
    # D2.3b-2: with any Deal, one more query fetches every Deal's expenses (none without a Deal).
    with CaptureQueriesContext(connection) as one:
        detail(s, lead)
    assert len(one.captured_queries) == len(none.captured_queries) + 1
    for _ in range(3):
        d = open_deal(lead, dt.JV)
        Deal.objects.filter(pk=d.pk).update(status="closed", closed_at=timezone.now())
        Expense.objects.create(deal=d, amount=Decimal("5"))
    current = open_deal(lead, dt.NOVATION)
    Expense.objects.create(deal=current, amount=Decimal("7"))
    with django_assert_num_queries(len(one.captured_queries)):
        assert detail(s, lead)["current_deal"]["deal_type"]["key"] == "novation"
    deal_queries = [q["sql"] for q in none.captured_queries if '"deals_deal"' in q["sql"]]
    assert len(deal_queries) == 1, deal_queries
    expense_queries = [q["sql"] for q in one.captured_queries if '"deals_expense"' in q["sql"]]
    assert len(expense_queries) == 1, expense_queries


def test_the_schema_documents_current_deal_and_the_option_position():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    prop = components["LeadDetail"]["properties"]["current_deal"]
    ref = prop.get("allOf", [prop])[0].get("$ref") or prop.get("oneOf", [{}])[0].get("$ref")
    assert ref == "#/components/schemas/CurrentDeal", prop
    assert prop.get("nullable") is True or {"type": "null"} in prop.get("oneOf", []), prop
    assert set(components["CurrentDeal"]["properties"]) == CURRENT_DEAL_FIELDS
    assert set(components["CurrentDealType"]["properties"]) == {"id", "key", "label"}
    assert "position" in components["MoveFormOption"]["properties"]
    assert "position" not in components["MoveFormOption"].get("required", [])
