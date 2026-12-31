"""
Stage D2.2c-1: GET move-forms/ (read-only move-form definitions) and the board's gate hints.

Shape, requiredness (the live-confirmed rules, D2.2c-1a), option order, disabled cancellation options, the cancellation category /
reason relationship and the empty Title Issues category, company isolation, permissions, no
campaign or bot controls, flat query counts, the OpenAPI schema, and that every hint agrees with
the move service, which stays the authority (unsupported gates are refused; supported ones need their form).
"""

import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.access.models import MembershipPermission
from apps.accounts.models import Company
from apps.deal_settings.defaults import ensure_default_move_options
from apps.deal_settings.models import CancellationCategory, CancellationReason, MoveReason
from apps.leads import gates
from apps.leads.models import Lead
from apps.pipelines.models import Board, Stage

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db

GATE_ORDER = ["under_contract", "cold", "dead", "cancelled", "pre_operation_hold", "comping", "offer_ready", "offers_made"]


@pytest.fixture
def forms(crm):
    for key in ("c1", "c2"):
        ensure_default_move_options(crm[key])
    return crm


def url(s, company="c1"):
    return reverse("move-forms", kwargs={"company_id": s[company].pk})


def body_of(s, who="admin", company="c1"):
    res = api(s, who).get(url(s, company))
    assert res.status_code == 200, res.content
    return res.json()


def gate(body, key):
    return next(g for g in body["gates"] if g["key"] == key)


def field(body, key, name):
    return next(f for f in gate(body, key)["form"]["fields"] if f["name"] == name)


def option_labels(f):
    return [o["label"] for o in f["options"]]


# --- shape -------------------------------------------------------------------------------------


SUPPORTED = {"cold", "dead", "cancelled", "under_contract"}  # D2.2c-2 Phase 2; under_contract since D2.2c-3 H3


def test_every_gate_is_listed_with_its_support_and_refusal_code(forms):
    res = api(forms, "admin").get(url(forms))
    assert "no-store" in res["Cache-Control"]
    body = res.json()
    assert set(body) == {"gates"}
    assert [g["key"] for g in body["gates"]] == GATE_ORDER == [g.key for g in gates.ALL_GATES]
    for g in body["gates"]:
        assert set(g) == {"key", "supported", "refusal_code", "form"}
        # Supported exactly where the move service takes the form; a readable form alone never makes it so.
        assert g["supported"] is (g["key"] in SUPPORTED)
        assert (g["refusal_code"] is None) is g["supported"]
    assert gate(body, "pre_operation_hold")["refusal_code"] == "pre_operation_hold_off"
    unsupported = {g["refusal_code"] for g in body["gates"] if g["key"] not in SUPPORTED | {"pre_operation_hold"}}
    assert unsupported == {"move_form_unavailable"}


def test_forms_are_published_only_for_cold_dead_cancelled_and_the_under_contract_deal_type(forms):
    body = body_of(forms)
    published = {g["key"] for g in body["gates"] if g["form"] is not None}
    # D2.2c-3: H1 published the deal type, H3 the whole hand-off form and support.
    assert published == {"under_contract", "cold", "dead", "cancelled"}
    assert [f["name"] for f in gate(body, "under_contract")["form"]["fields"]] == [
        "deal_type", "contract_price", "listed_at", "projected_fee", "scheduled_closing_date", "contract_sent_on",
        "listing_agreement_sent_on", "dispo", "tc", "note",
    ]
    assert gate(body, "under_contract")["supported"] is True
    for key in ("under_contract", "cold", "dead", "cancelled"):
        for f in gate(body, key)["form"]["fields"]:
            assert set(f) == {"name", "type", "required", "required_when", "otherwise_required", "depends_on", "options",
                              "applies_when", "default"}  # applies_when: H3 (null outside the hand-off); default: H5
            if key != "under_contract":
                assert f["applies_when"] is None
            if f["name"] not in ("dispo", "tc"):
                assert f["default"] is None  # H5: only the member fields carry a default


def test_requiredness_is_the_live_confirmed_rules(forms):
    body = body_of(forms)
    assert [(f["name"], f["type"], f["required"]) for f in gate(body, "cold")["form"]["fields"]] == [
        ("reason", "choice", "yes"),  # no note on the cold form [LEO]
    ]
    assert [(f["name"], f["type"], f["required"]) for f in gate(body, "dead")["form"]["fields"]] == [
        ("reason", "choice", "yes"), ("note", "text", "no"),
    ]
    assert field(body, "dead", "note")["options"] is None
    cancelled = gate(body, "cancelled")["form"]["fields"]
    assert [(f["name"], f["type"], f["required"]) for f in cancelled] == [
        ("category", "choice", "yes"), ("reason", "choice", "conditional"), ("note", "text", "conditional"),
    ]
    reason = field(body, "cancelled", "reason")
    assert reason["required_when"] == {"field": "category", "option_flag": "requires_reason"}
    assert reason["otherwise_required"] == "no" and reason["depends_on"] == "category"
    note = field(body, "cancelled", "note")
    assert note["required_when"] == {"field": "reason", "option_flag": "requires_note"}
    assert note["otherwise_required"] == "no"
    for key in ("cold", "dead"):
        f = field(body, key, "reason")
        assert f["required_when"] is None and f["otherwise_required"] is None and f["depends_on"] is None
    assert field(body, "dead", "note")["required_when"] is None
    category = field(body, "cancelled", "category")
    assert category["required_when"] is None and category["otherwise_required"] is None
    text = json.dumps(body).lower()
    for word in ("message", "error"):  # validation wording is unknown [UNK]: none is published
        assert word not in text, word


def test_no_requiredness_is_left_unknown(forms):
    fields = [f for g in body_of(forms)["gates"] if g["form"] for f in g["form"]["fields"]]
    assert "unknown" not in {f["required"] for f in fields} | {f["otherwise_required"] for f in fields}


def test_title_issues_requires_no_reason_and_every_other_category_does(forms):
    flags = {o["key"]: o["requires_reason"] for o in field(body_of(forms), "cancelled", "category")["options"]}
    assert flags == {"underwriting": True, "seller_issues": True, "title_issues": False, "seller_not_disclosing": True}


def test_only_other_requires_a_note(forms):
    body = body_of(forms)
    keys = {o["id"]: o["key"] for o in field(body, "cancelled", "category")["options"]}
    needs = sorted((keys[r["parent_id"]], r["key"]) for r in field(body, "cancelled", "reason")["options"] if r["requires_note"])
    assert needs == [("seller_issues", "other"), ("seller_not_disclosing", "other"), ("underwriting", "other")]
    for key in ("cold", "dead"):  # reason flags never drive a requirement on these forms
        assert not any(o["requires_note"] or o["requires_reason"] for o in field(body, key, "reason")["options"])
    assert not any(o["requires_reason"] for o in field(body, "cancelled", "reason")["options"])


def test_a_category_whose_reasons_are_all_disabled_requires_no_reason(forms):
    """[INF] requires_reason follows the category's enabled reasons (the general form of "except Title
    Issues"); a category that gains a reason requires one."""
    s = forms
    CancellationReason.objects.filter(company=s["c1"], category__key="underwriting").update(is_enabled=False)
    title = CancellationCategory.objects.get(company=s["c1"], key="title_issues")
    CancellationReason.objects.create(company=s["c1"], category=title, key="lien_found", label="Lien found")
    flags = {o["key"]: o["requires_reason"] for o in field(body_of(s), "cancelled", "category")["options"]}
    assert flags["underwriting"] is False and flags["title_issues"] is True


def test_no_campaign_or_bot_control_is_exposed(forms):
    text = json.dumps(body_of(forms)).lower()
    for word in ("campaign", "bot", "drip"):
        assert word not in text, word


# --- options ---------------------------------------------------------------------------------


def test_options_are_the_documented_lists_in_order(forms):
    body = body_of(forms)
    assert option_labels(field(body, "cold", "reason")) == ["Low equity", "Price too high", "Not ready"]
    dead = option_labels(field(body, "dead", "reason"))
    assert len(dead) == len(set(dead)) == 18 and dead[:3] == ["Sold", "Not Selling", "Listed"]
    assert dead[-2:] == ["Mobile Home on Leased Land", "Contract Cancelled"]  # [LEO] live order
    assert option_labels(field(body, "cancelled", "category")) == [
        "Underwriting", "Seller Issues", "Title Issues", "Seller Not Disclosing",
    ]
    opt = field(body, "cold", "reason")["options"][0]
    assert set(opt) == {"id", "key", "label", "parent_id", "requires_note", "requires_reason"}
    assert opt["key"] == "low_equity" and opt["parent_id"] is None
    assert opt["requires_note"] is False and opt["requires_reason"] is False


def test_cancellation_reasons_belong_to_their_category_and_title_issues_is_empty(forms):
    body = body_of(forms)
    categories = {o["key"]: o["id"] for o in field(body, "cancelled", "category")["options"]}
    reasons = field(body, "cancelled", "reason")["options"]
    by_category = {}
    for r in reasons:
        by_category.setdefault(r["parent_id"], []).append((r["label"], r["requires_note"]))
    assert by_category[categories["underwriting"]] == [
        ("Overestimated ARV / List Price", False), ("Underestimated Rehab Budget", False), ("Other", True),
    ]
    assert by_category[categories["seller_issues"]] == [
        ("Seller backed out / Ghosted us", False), ("Seller owes too much", False), ("Other", True),
    ]
    assert categories["title_issues"] not in by_category  # documented "(empty)": no reasons, none invented
    assert set(by_category) == set(categories.values()) - {categories["title_issues"]}
    for r in reasons:
        row = CancellationReason.objects.get(pk=r["id"])
        assert str(row.category_id) == r["parent_id"]


def test_order_follows_position_then_label(forms):
    s = forms
    MoveReason.objects.filter(company=s["c1"], kind="cold", key="not_ready").update(position=0)
    MoveReason.objects.filter(company=s["c1"], kind="cold", key="low_equity").update(position=5)
    CancellationCategory.objects.filter(company=s["c1"], key="seller_not_disclosing").update(position=0)
    assert option_labels(field(body_of(s), "cold", "reason")) == ["Not ready", "Price too high", "Low equity"]
    body = body_of(s)
    assert option_labels(field(body, "cancelled", "category"))[0] == "Seller Not Disclosing"
    assert option_labels(field(body, "cancelled", "reason"))[:3] == [
        "Seller misled us on condition", "Seller was unaware of condition", "Other",
    ]


def test_disabled_cancellation_options_are_left_out(forms):
    """LEO's Disable exists for cancellation categories and reasons only [LEO]; cold and dead reasons
    have Net/Excluded instead, and nothing in the clone disables them."""
    s = forms
    CancellationReason.objects.filter(company=s["c1"], category__key="underwriting", key="other").update(is_enabled=False)
    CancellationCategory.objects.filter(company=s["c1"], key="seller_issues").update(is_enabled=False)
    body = body_of(s)
    assert len(option_labels(field(body, "dead", "reason"))) == 18
    assert option_labels(field(body, "cancelled", "category")) == ["Underwriting", "Title Issues", "Seller Not Disclosing"]
    reasons = field(body, "cancelled", "reason")["options"]
    under = next(o["id"] for o in field(body, "cancelled", "category")["options"] if o["key"] == "underwriting")
    assert [r["label"] for r in reasons if r["parent_id"] == under] == ["Overestimated ARV / List Price", "Underestimated Rehab Budget"]
    assert "Seller backed out / Ghosted us" not in [r["label"] for r in reasons]  # a disabled category hides its reasons


def test_renamed_and_added_options_are_shown(forms):
    s = forms
    MoveReason.objects.filter(company=s["c1"], kind="cold", key="not_ready").update(label="Not ready yet")
    MoveReason.objects.create(company=s["c1"], kind="cold", key="moving", label="Moving away", position=10)
    labels = option_labels(field(body_of(s), "cold", "reason"))
    assert labels == ["Low equity", "Price too high", "Not ready yet", "Moving away"]


def test_a_company_without_options_gets_empty_lists_not_an_error(crm):
    body = body_of(crm)
    assert field(body, "cold", "reason")["options"] == []
    assert field(body, "cancelled", "reason")["options"] == []


# --- tenancy and permissions -------------------------------------------------------------------


def test_company_isolation(forms):
    s = forms
    MoveReason.objects.filter(company=s["c2"], kind="cold", key="low_equity").update(label="Theirs only")
    CancellationCategory.objects.filter(company=s["c2"], key="title_issues").update(is_enabled=False)
    mine = body_of(s)
    assert "Theirs only" not in option_labels(field(mine, "cold", "reason"))
    assert "Title Issues" in option_labels(field(mine, "cancelled", "category"))
    ids = {o["id"] for g in mine["gates"] if g["form"] for f in g["form"]["fields"] for o in (f["options"] or [])}
    assert MoveReason.objects.filter(pk__in=ids, company=s["c2"]).count() == 0
    assert CancellationCategory.objects.filter(pk__in=ids, company=s["c2"]).count() == 0
    assert CancellationReason.objects.filter(pk__in=ids, company=s["c2"]).count() == 0
    assert "Theirs only" in option_labels(field(body_of(s, "other", "c2"), "cold", "reason"))


def test_a_member_of_another_company_is_refused(forms):
    assert api(forms, "other").get(url(forms)).status_code == 404


def test_leads_view_is_required(forms):
    s = forms
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.view"], effect="deny")
    assert api(s, "user").get(url(s)).status_code == 403


@pytest.mark.parametrize("who", ["admin", "user", "ro"])
def test_every_level_with_leads_view_may_read(forms, who):
    assert body_of(forms, who)["gates"]


def test_suspended_company_is_403(forms):
    s = forms
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert api(s, "admin").get(url(s)).status_code == 403
    assert api(s, "user").get(url(s)).status_code == 403


def test_anonymous_is_refused(forms):
    assert APIClient().get(url(forms)).status_code == 401


def test_the_endpoint_is_read_only(forms):
    client = api(forms, "admin")
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(url(forms), {}, format="json").status_code == 405, method


def test_query_count_is_flat(forms):
    s = forms
    client = api(s, "admin")
    with CaptureQueriesContext(connection) as small:
        client.get(url(s))
    for i in range(30):
        MoveReason.objects.create(company=s["c1"], kind="dead", key=f"extra_{i}", label=f"Extra {i}", position=50 + i)
    with CaptureQueriesContext(connection) as large:
        assert client.get(url(s)).status_code == 200
    assert len(small) == len(large) <= 12, (len(small), len(large))


# --- board gate hints --------------------------------------------------------------------------


def board_view(s, key, who="admin"):
    b = Board.objects.get(company=s["c1"], key=key)
    res = api(s, who).get(reverse("board-view", kwargs={"company_id": s["c1"].pk, "board_id": b.pk}))
    assert res.status_code == 200
    return res.json()


def hints(body):
    return {c["key"]: (c["move_gate"], c["entry_gate"]) for c in body["columns"]}


def h(key):
    return {"key": key, "supported": getattr(gates, key.upper()).supported}


def test_active_leads_hints(crm):
    body = board_view(crm, "active_leads")
    assert hints(body) == {
        "new_leads": (None, None), "discovery": (None, None), "contact_made": (None, None),
        "due_dilligence": (h("comping"), h("comping")), "offer_ready": (h("offer_ready"), h("offer_ready")),
        "offers_made": (h("offers_made"), h("offers_made")),
        "under_contract_pre_operation": (h("pre_operation_hold"), h("pre_operation_hold")),
    }
    assert body["handoff"]["entry_gate"] == h("under_contract")


def test_board_gates_apply_only_when_entering_from_another_board(crm):
    for key, g in (("cold_leads", "cold"), ("dead_leads", "dead"), ("under_contract", "under_contract")):
        for move_gate, entry_gate in hints(board_view(crm, key)).values():
            assert move_gate is None and entry_gate == h(g), key


def test_cancelled_is_gated_from_anywhere_and_the_unresolved_cancel_stage_is_not(crm):
    cs = hints(board_view(crm, "canceled_and_stuck"))
    assert cs["cancelled"] == (h("cancelled"), h("cancelled"))
    assert all(v == (None, None) for k, v in cs.items() if k != "cancelled")
    assert hints(board_view(crm, "under_contract"))["cancel"][0] is None  # UNRESOLVED in gates.py, not gated


def test_hints_expose_nothing_but_key_and_supported(crm):
    body = board_view(crm, "active_leads")
    for c in body["columns"]:
        for g in (c["move_gate"], c["entry_gate"]):
            assert g is None or set(g) == {"key", "supported"}
    assert set(body["handoff"]["entry_gate"]) == {"key", "supported"}


def test_hints_are_shown_to_read_only_members_too(crm):
    assert hints(board_view(crm, "active_leads", "ro")) == hints(board_view(crm, "active_leads", "admin"))


def test_every_hint_agrees_with_the_move_service(crm):
    """For every column of every board: the move service refuses exactly what the hints announce."""
    s = crm
    lead_id = post_lead(s, "admin", first_name="Probe").json()["id"]
    client = api(s, "admin")
    move_url = reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})

    def attempt(origin, target):
        Lead.objects.filter(pk=lead_id).update(board_id=origin.board_id, stage_id=origin.pk)
        version = Lead.objects.get(pk=lead_id).version
        res = client.post(move_url, {"expected_version": version, "board": str(target.board_id),
                                     "stage": str(target.pk)}, format="json")
        if res.status_code == 200:
            return None
        gate = res.json()["gate"]
        return (res.status_code, res.json()["code"], gate["key"] if gate else None)

    def expected(g, target):
        # An automation-only stage is refused before any gate (``gates.refuse_automation_only``); the
        # board API announces it per stage (``manual_move``), not in the gate hints.
        if not target.manual_move:
            automation_only.append(target.key)
            return (409, "stage_automation_only", None)
        if g is None:
            return None
        if g["supported"]:  # a supported gate without its form (D2.2c-2 Phase 2)
            return (409, "move_form_required", g["key"])
        return (409, gates.refusal_code(getattr(gates, g["key"].upper())), g["key"])

    checked, automation_only = 0, []
    for b in Board.objects.filter(company=s["c1"]):
        body = board_view(s, b.key)
        stages = list(Stage.objects.select_related("board").filter(board=b).order_by("position"))
        other = Stage.objects.filter(company=s["c1"]).exclude(board=b).order_by("board__position", "position").first()
        for col in body["columns"]:
            target = next(st for st in stages if str(st.pk) == col["id"])
            sibling = next((st for st in stages if st.pk != target.pk), None)
            if sibling is not None:  # a one-stage board (Closed) has no move within it
                assert attempt(sibling, target) == expected(col["move_gate"], target), (b.key, target.key, "within")
                checked += 1
            assert attempt(other, target) == expected(col["entry_gate"], target), (b.key, target.key, "entry")
            checked += 1
        if body["handoff"]:
            target = Stage.objects.select_related("board").get(company=s["c1"], board__key="under_contract", key="under_contract")
            sibling = next(st for st in stages if st.key == "new_leads")
            assert attempt(sibling, target) == expected(body["handoff"]["entry_gate"], target)
    one_stage = sum(1 for b in Board.objects.filter(company=s["c1"]) if b.stages.count() == 1)
    assert checked == 2 * Stage.objects.filter(company=s["c1"]).count() - one_stage
    # Responding and Resurfaced, each within the Cold board and entering it from another board.
    assert sorted(automation_only) == ["responding", "responding", "resurfaced", "resurfaced"]


def test_the_handoff_hint_agrees_with_the_move_service_from_every_sales_column(crm):
    """
    The hand-off hint is ``gate_into`` for the source board's first stage (where a hand-off lands),
    entered from another board: for a lead in ANY Active Leads column, the move service refuses the
    hand-off with exactly that gate. A Sales-only member (no Operations permission) sees the same hint.
    """
    s = crm
    body = board_view(s, "active_leads")
    assert body["handoff"]["entry_gate"] == h("under_contract")
    first = Stage.objects.filter(company=s["c1"], board__key="under_contract").order_by("position", "name").first()
    assert first.key == "under_contract"
    lead_id = post_lead(s, "admin", first_name="Handoff").json()["id"]
    move_url = reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    for origin in Stage.objects.filter(company=s["c1"], board__key="active_leads"):
        Lead.objects.filter(pk=lead_id).update(board_id=origin.board_id, stage_id=origin.pk)
        version = Lead.objects.get(pk=lead_id).version
        res = api(s, "admin").post(move_url, {"expected_version": version, "board": str(first.board_id),
                                              "stage": str(first.pk)}, format="json")
        assert res.status_code == 409, origin.key
        # D2.2c-3 H3: the hand-off is supported; without its form it is move_form_required.
        assert (res.json()["code"], res.json()["gate"]["key"]) == ("move_form_required", "under_contract"), origin.key
    MembershipPermission.objects.create(membership=s["ro"], permission=s["catalog"]["pipeline_operations.view"], effect="deny")
    sales_only = board_view(s, "active_leads", "ro")
    assert sales_only["handoff"]["entry_gate"] == h("under_contract")
    assert set(sales_only["handoff"]) == {"id", "name", "source_board", "count", "cards", "next_cursor", "entry_gate"}


def test_the_handoff_hint_follows_the_source_boards_first_stage(crm):
    s = crm
    Stage.objects.filter(company=s["c1"], board__key="under_contract").delete()
    assert board_view(s, "active_leads")["handoff"]["entry_gate"] is None  # nowhere to land: no hint


def test_board_overview_query_count_is_unchanged_by_hints(crm, django_assert_max_num_queries):
    with django_assert_max_num_queries(16):  # the D2.0 overview cap: hints cost no query
        board_view(crm, "active_leads")


# --- schema ------------------------------------------------------------------------------------


def test_the_schema_documents_move_forms_and_hints():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    path = schema["paths"]["/api/v1/companies/{company_id}/move-forms/"]
    assert set(path) - {"parameters"} == {"get"}
    assert {"200", "403", "404"} <= set(path["get"]["responses"])
    components = schema["components"]["schemas"]
    assert {"key", "supported", "refusal_code", "form"} == set(components["MoveGateDefinition"]["properties"])
    assert {"move_gate", "entry_gate"} <= set(components["BoardColumn"]["properties"])
    assert "entry_gate" in components["HandoffColumn"]["properties"]
    assert set(components["GateHint"]["properties"]) == {"key", "supported"}
