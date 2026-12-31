"""
Stage D2.3b-1: Deal and Acquisitions editing (``apps.leads.deal_editing``).

1. The hand-off's editable Under contract date (company-local business date).
2. The current Deal stays visible and editable when cancelled or closed.
3. PATCH leads/{id}/deals/{deal_id}/: buyer price, revenue, deal type, Under contract date.
4. PATCH leads/{id}/acquisitions/: the 12-field Save, atomic across the Lead and the Deal.
5. Offer % (stored, three decimals, never calculated) and the calculated Under MAO.
"""

import uuid
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company
from apps.deal_settings import deal_types as dt
from apps.deal_settings.models import DealType
from apps.deals.models import Deal
from apps.leads.editing import business_date
from apps.leads.models import Lead, LeadEvent

from .conftest import api, lead_url, post_lead
from .test_handoff import cancelled_form, dtype, h, handed_off, post  # noqa: F401  (h is a fixture)

# --- helpers ---------------------------------------------------------------------------------


def deal_url(s, deal, lead=None, company="c1"):
    return reverse("lead-deal", kwargs={
        "company_id": s[company].pk, "lead_id": lead or s["lead"], "deal_id": getattr(deal, "pk", deal),
    })


def acq_url(s, lead=None, company="c1"):
    return reverse("lead-acquisitions", kwargs={"company_id": s[company].pk, "lead_id": lead or s["lead"]})


def patch_deal(s, deal, body, who="admin", **kw):
    return api(s, who).patch(deal_url(s, deal, **kw), body, format="json")


def patch_acq(s, body, who="admin", **kw):
    return api(s, who).patch(acq_url(s, **kw), body, format="json")


def lead_row(s):
    return Lead.objects.get(pk=s["lead"])


def the_deal(s):
    return Deal.objects.get(lead_id=s["lead"])


def events(s, kind):
    return list(LeadEvent.objects.filter(lead_id=s["lead"], kind=kind).order_by("created_at", "id"))


def snapshot(s):
    lead, deal = lead_row(s), the_deal(s)
    lead_fields = ("version", "asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao",
                   "offer_pct", "list_price")
    deal_fields = ("version", "deal_type_id", "contract_price", "listed_at", "projected_fee", "under_contract_on",
                   "buyer_price", "revenue", "contract_sent_on", "listing_agreement_sent_on")
    return ({f: getattr(lead, f) for f in lead_fields}, {f: getattr(deal, f) for f in deal_fields},
            LeadEvent.objects.filter(lead_id=s["lead"]).count())


def close(deal, status):
    stamp = timezone.now()
    Deal.objects.filter(pk=deal.pk).update(status=status, **{f"{status}_at": stamp})


ALL_12 = {
    "contract_price": "155000.00", "projected_fee": "13000.00", "asking_price": "210000.00", "last_offer": "140000.00",
    "arv": "300000.00", "cash_mao": "190000.00", "rehab_estimate": "25000.00", "novation_mao": "230000.00",
    "offer_pct": "62.125", "list_price": "289000.00", "under_contract_on": "2026-12-15",
}


# --- 1. the hand-off's Under contract date ---------------------------------------------------


def test_business_date_uses_the_company_timezone():
    instant = datetime(2026, 12, 31, 20, 0, tzinfo=dt_timezone.utc)
    assert business_date("Pacific/Kiritimati", instant) == date(2027, 1, 1)  # UTC+14
    assert business_date("America/Los_Angeles", instant) == date(2026, 12, 31)
    assert business_date("Not/AZone", instant) == date(2026, 12, 31)  # invalid: UTC
    assert business_date(None, instant) == date(2026, 12, 31)


def test_the_handoff_sets_the_under_contract_date_to_the_companys_local_date(h):
    s = h
    Company.objects.filter(pk=s["c1"].pk).update(timezone="Pacific/Kiritimati")
    body = handed_off(s).json()
    deal = the_deal(s)
    assert deal.under_contract_on == business_date("Pacific/Kiritimati", deal.opened_at)
    assert body["current_deal"]["under_contract_on"] == deal.under_contract_on.isoformat()
    assert body["current_deal"]["version"] == 1


# --- 2. the current Deal stays visible and editable ------------------------------------------


@pytest.mark.parametrize("status", ["cancelled", "closed"])
def test_a_cancelled_or_closed_deal_stays_current_and_editable(h, status):
    s = h
    handed_off(s)
    deal = the_deal(s)
    close(deal, status)
    got = api(s, "admin").get(lead_url(s, s["lead"])).json()["current_deal"]
    assert (got["id"], got["status"]) == (str(deal.pk), status) and got[f"{status}_at"]
    res = patch_deal(s, deal, {"expected_version": 1, "revenue": "9000", "buyer_price": "170000"})
    assert res.status_code == 200, res.json()
    deal.refresh_from_db()
    assert (deal.status, deal.revenue, deal.buyer_price, deal.version) == (
        status, Decimal("9000.00"), Decimal("170000.00"), 2)
    assert getattr(deal, f"{status}_at") is not None


def test_the_cancelled_gate_keeps_the_deal_current_and_editable(h):
    s = h
    handed_off(s)
    target = Lead.objects.get(pk=s["lead"])
    from .test_handoff import stage
    res = post(s, "admin", stage(s, "canceled_and_stuck", "cancelled"), target.version, cancelled_form(s))
    assert res.status_code == 200, res.json()
    current = res.json()["current_deal"]
    assert current["status"] == "cancelled" and current["version"] == 2
    res = patch_deal(s, current["id"], {"expected_version": 2, "deal_type": str(dtype(s, dt.NOVATION).pk)})
    assert res.status_code == 200, res.json()
    assert res.json()["current_deal"]["deal_type"]["key"] == dt.NOVATION


# --- 3. PATCH the Deal -------------------------------------------------------------------------


def test_edit_buyer_price_revenue_and_date_bumps_the_deal_version_and_logs_it(h):
    s = h
    handed_off(s)
    deal, lead_version = the_deal(s), lead_row(s).version
    res = patch_deal(s, deal, {"expected_version": 1, "buyer_price": "175000", "revenue": "10500.5",
                               "under_contract_on": "2026-12-01"})
    assert res.status_code == 200, res.json()
    got = res.json()["current_deal"]
    assert (got["buyer_price"], got["revenue"], got["under_contract_on"], got["version"]) == (
        "175000.00", "10500.50", "2026-12-01", 2)
    assert lead_row(s).version == lead_version  # the Deal has its own version
    [event] = events(s, "deal_updated")
    assert event.actor_id == s["admin"].pk and event.data["deal"] == str(deal.pk)
    assert event.data["changes"]["buyer_price"] == {"old": None, "new": "175000.00"}
    assert event.data["changes"]["revenue"] == {"old": None, "new": "10500.50"}
    assert set(event.data["changes"]) == {"buyer_price", "revenue", "under_contract_on"}
    activity = api(s, "admin").get(reverse("lead-activity", kwargs={"company_id": s["c1"].pk, "lead_id": s["lead"]}))
    assert "deal_updated" in [item["kind"] for item in activity.json()["results"]]


def test_values_can_be_cleared_with_null(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    patch_deal(s, deal, {"expected_version": 1, "revenue": "100"})
    res = patch_deal(s, deal, {"expected_version": 2, "revenue": None, "under_contract_on": None})
    assert res.status_code == 200, res.json()
    deal.refresh_from_db()
    assert deal.revenue is None and deal.under_contract_on is None and deal.version == 3


def test_a_no_op_writes_nothing(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    before = snapshot(s)
    res = patch_deal(s, deal, {"expected_version": 1, "deal_type": str(deal.deal_type_id)})
    assert res.status_code == 200 and snapshot(s) == before


def test_a_stale_deal_version_is_refused_and_writes_nothing(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    patch_deal(s, deal, {"expected_version": 1, "revenue": "1"})
    before = snapshot(s)
    res = patch_deal(s, deal, {"expected_version": 1, "revenue": "2"})
    assert res.status_code == 409 and res.json()["code"] == "deal_version_conflict"
    assert res.json()["current_version"] == 2 and snapshot(s) == before


def test_status_identity_and_lifecycle_fields_are_not_editable(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    for name, value in (("status", "closed"), ("opened_at", "2020-01-01T00:00:00Z"), ("cancelled_at", None),
                        ("closed_at", None), ("company", str(s["c2"].pk)), ("lead", str(uuid.uuid4())),
                        ("projected_fee", "1"), ("contract_price", "1")):
        res = patch_deal(s, deal, {"expected_version": 1, name: value})
        assert res.status_code == 400 and res.json()["code"] == "unknown_field", (name, res.json())
    deal.refresh_from_db()
    assert deal.version == 1 and deal.status == "open"


def test_deal_not_found_and_not_current(h):
    s = h
    handed_off(s)
    res = patch_deal(s, uuid.uuid4(), {"expected_version": 1, "revenue": "1"})
    assert res.status_code == 404 and res.json()["code"] == "deal_not_found"
    deal = the_deal(s)
    close(deal, "closed")
    newer = Deal.objects.create(lead_id=s["lead"], deal_type=dtype(s, dt.JV))  # an open Deal outranks history
    res = patch_deal(s, deal, {"expected_version": 1, "revenue": "1"})
    assert res.status_code == 409 and res.json()["code"] == "deal_not_current"
    assert patch_deal(s, newer, {"expected_version": 1, "revenue": "1"}).status_code == 200


def test_another_leads_deal_is_not_found(h):
    s = h
    handed_off(s)
    other = post_lead(s, "admin", first_name="Other").json()["id"]
    res = patch_deal(s, the_deal(s), {"expected_version": 1, "revenue": "1"}, lead=other)
    assert res.status_code == 404 and res.json()["code"] == "deal_not_found"


def test_amounts_must_not_be_negative(h):
    s = h
    handed_off(s)
    res = patch_deal(s, the_deal(s), {"expected_version": 1, "revenue": "-1"})
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


def test_read_only_members_and_other_companies_cannot_edit(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    assert patch_deal(s, deal, {"expected_version": 1, "revenue": "1"}, who="ro").status_code == 403
    assert patch_deal(s, deal, {"expected_version": 1, "revenue": "1"}, who="other").status_code in (403, 404)
    res = api(s, "other").patch(deal_url(s, deal, company="c2"), {"expected_version": 1, "revenue": "1"},
                                format="json")
    assert res.status_code == 404
    assert patch_acq(s, {"expected_version": 2, "arv": "1"}, who="ro").status_code == 403
    assert the_deal(s).version == 1 and lead_row(s).arv is None


def test_a_user_with_leads_edit_may_edit(h):
    s = h
    handed_off(s)
    res = patch_deal(s, the_deal(s), {"expected_version": 1, "revenue": "5"}, who="user")
    assert res.status_code == 200, res.json()


def test_a_suspended_company_is_refused(h):
    s = h
    handed_off(s)
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    res = patch_deal(s, the_deal(s), {"expected_version": 1, "revenue": "5"})
    assert res.status_code == 403 and the_deal(s).revenue is None


# --- deal type changes -------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["open", "cancelled", "closed"])
def test_the_deal_type_changes_on_open_cancelled_and_closed_deals(h, status):
    s = h
    handed_off(s)
    deal = the_deal(s)
    if status != "open":
        close(deal, status)
    res = patch_deal(s, deal, {"expected_version": 1, "deal_type": str(dtype(s, dt.CREATIVE).pk)})
    assert res.status_code == 200, res.json()
    deal.refresh_from_db()
    assert (deal.deal_type_key, deal.status, deal.contract_price, deal.version) == (
        dt.CREATIVE, status, Decimal("150000.00"), 2)
    assert events(s, "deal_updated")[0].data["changes"]["deal_type"] == {
        "old": str(dtype(s, "cash").pk), "new": str(dtype(s, dt.CREATIVE).pk)}


def test_contract_to_listing_moves_the_variant_values_and_back_restores_them(h):
    s = h
    handed_off(s, contract_sent_on="2026-12-20")
    deal = the_deal(s)
    res = patch_deal(s, deal, {"expected_version": 1, "deal_type": str(dtype(s, dt.RETAIL_LISTING).pk)})
    assert res.status_code == 200, res.json()
    deal.refresh_from_db()
    assert (deal.contract_price, deal.listed_at) == (None, Decimal("150000.00"))
    assert (deal.contract_sent_on, deal.listing_agreement_sent_on) == (None, date(2026, 12, 20))
    assert patch_deal(s, deal, {"expected_version": 2, "deal_type": str(dtype(s, "cash").pk)}).status_code == 200
    deal.refresh_from_db()
    assert (deal.contract_price, deal.listed_at, deal.contract_sent_on) == (Decimal("150000.00"), None, date(2026, 12, 20))


def test_disabled_removed_and_foreign_types_are_refused(h):
    s = h
    handed_off(s)
    deal = the_deal(s)
    DealType.objects.filter(company=s["c1"], key=dt.JV).update(is_enabled=False)
    removed = DealType.objects.create(company=s["c1"], key="custom_removed", label="Custom", position=99,
                                      is_builtin=False, removed_at=timezone.now())  # built-ins are never removed
    cases = {dtype(s, dt.JV).pk: "option_disabled", removed.pk: "option_not_found",
             dtype(s, "cash", company="c2").pk: "option_not_found", uuid.uuid4(): "option_not_found"}
    for type_id, code in cases.items():
        res = patch_deal(s, deal, {"expected_version": 1, "deal_type": str(type_id)})
        assert res.status_code == 400 and res.json()["code"] == "deal_edit_invalid", res.json()
        assert res.json()["fields"] == {"deal_type": [{"code": code}]}
    assert the_deal(s).version == 1


def test_keeping_a_type_that_was_disabled_meanwhile_is_allowed(h):
    s = h
    handed_off(s)
    DealType.objects.filter(company=s["c1"], key="cash").update(is_enabled=False)
    deal = the_deal(s)
    res = patch_deal(s, deal, {"expected_version": 1, "deal_type": str(deal.deal_type_id), "revenue": "3"})
    assert res.status_code == 200, res.json()


# --- 4. the Acquisitions Save ------------------------------------------------------------------


def test_all_twelve_fields_save_together(h):
    s = h
    handed_off(s)
    lead, deal = lead_row(s), the_deal(s)
    body = {"expected_version": lead.version, "deal_expected_version": 1, "deal_type": str(dtype(s, dt.NOVATION).pk),
            **ALL_12}
    res = patch_acq(s, body)
    assert res.status_code == 200, res.json()
    got = res.json()
    for name in ("asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao", "list_price"):
        assert got[name] == ALL_12[name], name
    assert got["offer_pct"] == "62.125" and got["version"] == lead.version + 1
    cur = got["current_deal"]
    assert (cur["contract_price"], cur["projected_fee"], cur["under_contract_on"], cur["version"]) == (
        "155000.00", "13000.00", "2026-12-15", 2)
    assert cur["deal_type"]["key"] == dt.NOVATION
    assert cur["under_mao"] == "75000.00"  # Novation MAO 230000 - 155000
    [lead_event] = events(s, "lead_updated")
    [deal_event] = events(s, "deal_updated")
    assert set(lead_event.data["changes"]) == {
        "asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao", "offer_pct", "list_price"}
    assert set(deal_event.data["changes"]) == {"contract_price", "projected_fee", "deal_type", "under_contract_on"}
    assert lead_event.actor_id == deal_event.actor_id == s["admin"].pk
    deal.refresh_from_db()
    assert deal.deal_type_key == dt.NOVATION


def test_a_stale_lead_version_saves_nothing(h):
    s = h
    handed_off(s)
    before = snapshot(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version - 1, "deal_expected_version": 1, **ALL_12})
    assert res.status_code == 409 and res.json()["code"] == "version_conflict"
    assert res.json()["current_version"] == lead_row(s).version and snapshot(s) == before


def test_a_stale_deal_version_saves_nothing_not_even_the_lead_fields(h):
    s = h
    handed_off(s)
    patch_deal(s, the_deal(s), {"expected_version": 1, "revenue": "1"})
    before = snapshot(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "deal_expected_version": 1, **ALL_12})
    assert res.status_code == 409 and res.json()["code"] == "deal_version_conflict"
    assert res.json()["current_version"] == 2 and snapshot(s) == before


def test_an_invalid_deal_field_saves_nothing(h):
    s = h
    handed_off(s, key=dt.RETAIL_LISTING)
    before = snapshot(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "deal_expected_version": 1,
                        "asking_price": "1", "contract_price": "5"})
    assert res.status_code == 400 and res.json()["code"] == "deal_edit_invalid"
    assert res.json()["fields"] == {"contract_price": [{"code": "not_allowed"}]}
    assert snapshot(s) == before


def test_a_listing_deal_takes_listed_at(h):
    s = h
    handed_off(s, key=dt.RETAIL_LISTING)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "deal_expected_version": 1, "listed_at": "330000",
                        "contract_price": None})
    assert res.status_code == 200, res.json()
    assert res.json()["current_deal"]["listed_at"] == "330000.00"


def test_deal_fields_need_the_deal_version(h):
    s = h
    handed_off(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "projected_fee": "1"})
    assert res.status_code == 400 and res.json()["code"] == "deal_expected_version_required"


def test_deal_fields_on_a_lead_without_a_deal(h):
    s = h
    lead = lead_row(s)
    res = patch_acq(s, {"expected_version": lead.version, "deal_expected_version": 1, "projected_fee": "1"})
    assert res.status_code == 409 and res.json()["code"] == "no_deal"
    res = patch_acq(s, {"expected_version": lead.version, "arv": "250000", "offer_pct": "70.5"})
    assert res.status_code == 200, res.json()
    assert (res.json()["arv"], res.json()["offer_pct"], res.json()["current_deal"]) == ("250000.00", "70.500", None)


def test_lead_only_fields_do_not_need_or_touch_the_deal(h):
    s = h
    handed_off(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "last_offer": "120000"})
    assert res.status_code == 200, res.json()
    assert the_deal(s).version == 1 and events(s, "deal_updated") == []


def test_unknown_fields_are_refused(h):
    s = h
    handed_off(s)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "buyer_price": "1"})
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"


def test_asking_price_and_novation_mao_are_one_value_on_both_paths(h):
    s = h
    handed_off(s)
    version = lead_row(s).version
    res = api(s, "admin").patch(lead_url(s, s["lead"]), {"expected_version": version, "asking_price": "111",
                                                          "novation_mao": "222"}, format="json")
    assert res.status_code == 200, res.json()
    res = patch_acq(s, {"expected_version": version + 1, "arv": "1"})
    assert (res.json()["asking_price"], res.json()["novation_mao"]) == ("111.00", "222.00")
    res = patch_acq(s, {"expected_version": version + 2, "asking_price": "333", "novation_mao": "444"})
    assert res.status_code == 200, res.json()
    detail = api(s, "admin").get(lead_url(s, s["lead"])).json()
    assert (detail["asking_price"], detail["novation_mao"], detail["version"]) == ("333.00", "444.00", version + 3)
    # the Additional Details path sees the new version (one record, one version)
    stale = api(s, "admin").patch(lead_url(s, s["lead"]), {"expected_version": version + 2, "asking_price": "1"},
                                  format="json")
    assert stale.status_code == 409


def test_company_isolation(h):
    s = h
    handed_off(s)
    res = api(s, "other").patch(acq_url(s, company="c2"), {"expected_version": 2, "arv": "1"}, format="json")
    assert res.status_code == 404
    res = patch_acq(s, {"expected_version": 2, "arv": "1"}, who="other")
    assert res.status_code in (403, 404)
    assert lead_row(s).arv is None


# --- 5. Offer % and Under MAO -----------------------------------------------------------------


def test_offer_pct_keeps_three_decimals_and_refuses_more(h):
    s = h
    version = lead_row(s).version
    res = patch_acq(s, {"expected_version": version, "offer_pct": "65.125"})
    assert res.status_code == 200 and res.json()["offer_pct"] == "65.125"
    assert lead_row(s).offer_pct == Decimal("65.125")
    res = patch_acq(s, {"expected_version": version + 1, "offer_pct": "65.1255"})
    assert res.status_code == 400 and "offer_pct" in res.json()["fields"]


def test_offer_pct_has_no_range_rule(h):
    s = h
    version = lead_row(s).version
    for i, value in enumerate(("0.000", "150.000", "-5.000")):
        res = patch_acq(s, {"expected_version": version + i, "offer_pct": value})
        assert res.status_code == 200 and res.json()["offer_pct"] == value, res.json()


def test_offer_pct_is_never_calculated_from_other_fields(h):
    s = h
    version = lead_row(s).version
    res = patch_acq(s, {"expected_version": version, "arv": "200000", "asking_price": "150000",
                        "last_offer": "120000", "cash_mao": "130000"})
    assert res.status_code == 200 and res.json()["offer_pct"] is None
    res = api(s, "admin").patch(lead_url(s, s["lead"]), {"expected_version": version + 1, "offer_pct": "61"},
                                format="json")
    assert res.status_code == 200 and res.json()["offer_pct"] == "61.000"
    res = patch_acq(s, {"expected_version": version + 2, "arv": "999999"})
    assert res.json()["offer_pct"] == "61.000"  # unchanged by an ARV change


@pytest.mark.parametrize("key,cash,novation,price,expected", [
    ("cash", "200000", None, "150000", "50000.00"),
    ("cash", "100000", "500000", "150000", "-50000.00"),   # not Novation: Cash MAO, may be negative
    ("cash", None, "500000", "150000", None),              # no applicable MAO
    (dt.NOVATION, "200000", "260000", "150000", "110000.00"),  # Novation MAO when set
    (dt.NOVATION, "200000", None, "150000", "50000.00"),   # Novation falls back to Cash MAO
    (dt.NOVATION, None, None, "150000", None),
])
def test_under_mao(h, key, cash, novation, price, expected):
    s = h
    handed_off(s, key=key, contract_price=price)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "cash_mao": cash, "novation_mao": novation})
    assert res.status_code == 200, res.json()
    assert res.json()["current_deal"]["under_mao"] == expected


def test_under_mao_is_null_for_a_listing_deal_and_never_stored(h):
    s = h
    handed_off(s, key=dt.RETAIL_LISTING)
    res = patch_acq(s, {"expected_version": lead_row(s).version, "cash_mao": "100"})
    assert res.json()["current_deal"]["under_mao"] is None
    assert not hasattr(Deal, "under_mao") and "under_mao" not in {f.name for f in Lead._meta.fields}
