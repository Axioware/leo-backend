"""
D1a-2b: the board API's per-stage ``move_restriction`` (``gates.destination_restriction``). Null for
a stage a manual move may be attempted into (possibly with a form); otherwise the refusal EVERY
manual move into the stage gets: automation-only (``stage_automation_only``) or an operational hold
(``pre_operation_hold_off``). The move service stays authoritative; these tests pin that the
metadata agrees with what it actually answers.
"""

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator

from apps.access.models import MembershipPermission
from apps.leads import gates
from apps.leads.models import Lead
from apps.pipelines.models import Board, Stage

from .conftest import api
from .test_move_gates import (  # noqa: F401  (g is a fixture)
    category,
    cold_form,
    creason,
    g,
    ids,
    reason,
    stage,
)

pytestmark = pytest.mark.django_db

AUTOMATION = {
    "kind": "automation_only", "code": "stage_automation_only", "gate": None,
}
HOLD = {
    "kind": "operational_hold", "code": "pre_operation_hold_off", "gate": "pre_operation_hold",
    "detail": "Moves into Under Contract, Pre Operation are refused while Pre-Operation hold is off.",
}


def list_url(s, company="c1"):
    return reverse("board-list", kwargs={"company_id": s[company].pk})


def detail_url(s, board_key, company="c1"):
    board = Board.objects.get(company=s[company], key=board_key)
    return reverse("board-detail", kwargs={"company_id": s[company].pk, "board_id": board.pk})


def restrictions(boards):
    return {(b["key"], st["key"]): st["move_restriction"] for b in boards for st in b["stages"]}


# --- field semantics ---------------------------------------------------------------------------


def test_the_board_list_marks_exactly_the_ai_only_stages_and_pre_dispo(g):
    res = api(g, "user").get(list_url(g))
    assert res.status_code == 200
    found = restrictions(res.json())
    restricted = {k: v for k, v in found.items() if v is not None}
    assert restricted == {
        ("cold_leads", "responding"): {**AUTOMATION, "detail": "Leads enter Responding through automation only."},
        ("cold_leads", "resurfaced"): {**AUTOMATION, "detail": "Leads enter Resurfaced through automation only."},
        ("active_leads", "under_contract_pre_operation"): HOLD,
    }
    # Every stage of every board carries the field.
    assert len(found) == Stage.objects.filter(company=g["c1"]).count()


@pytest.mark.parametrize("board_key, stage_key", [
    # Ordinary Active Leads stages, including the form-gated ones (Comping, Offer Ready, Offers Made).
    ("active_leads", "new_leads"), ("active_leads", "discovery"), ("active_leads", "due_dilligence"),
    ("active_leads", "offer_ready"), ("active_leads", "offers_made"),
    # Cold, Dead and Cancelled destinations: gated by a form, not restricted.
    ("cold_leads", "unresponsive"), ("cold_leads", "nurture"), ("cold_leads", "offer_made_cold"),
    ("dead_leads", "sold"), ("dead_leads", "not_selling"), ("dead_leads", "dead"),
    ("canceled_and_stuck", "cancelled"),
    # Operations stages.
    ("under_contract", "under_contract"), ("under_contract", "in_escrow"), ("canceled_and_stuck", "resolved_soon"),
    ("closed", "closed"),
])
def test_ordinary_and_form_gated_destinations_are_unrestricted(g, board_key, stage_key):
    found = restrictions(api(g, "admin").get(list_url(g)).json())
    assert found[(board_key, stage_key)] is None


def test_manual_move_is_unchanged_and_not_conflated_with_the_hold(g):
    stages = {(b["key"], st["key"]): st for b in api(g, "user").get(list_url(g)).json() for st in b["stages"]}
    pre = stages[("active_leads", "under_contract_pre_operation")]
    assert pre["manual_move"] is True and pre["move_restriction"]["kind"] == "operational_hold"
    for key in ("responding", "resurfaced"):
        assert stages[("cold_leads", key)]["manual_move"] is False
        assert stages[("cold_leads", key)]["move_restriction"]["kind"] == "automation_only"
    # The field set: existing fields kept, one added.
    assert list(pre) == ["id", "key", "name", "position", "color", "built_in", "is_protected", "is_active", "manual_move", "move_restriction"]


def test_the_board_detail_carries_the_same_metadata(g):
    cold_board = api(g, "user").get(detail_url(g, "cold_leads"))
    assert cold_board.status_code == 200
    assert {st["key"]: (st["move_restriction"] or {}).get("kind") for st in cold_board.json()["stages"]} == {
        "unresponsive": None, "nurture": None, "responding": "automation_only", "resurfaced": "automation_only", "offer_made_cold": None,
    }
    active = api(g, "user").get(detail_url(g, "active_leads")).json()
    assert {st["key"]: st["move_restriction"] for st in active["stages"] if st["move_restriction"]} == {"under_contract_pre_operation": HOLD}
    listed = restrictions(api(g, "user").get(list_url(g)).json())
    for body in (cold_board.json(), active):
        for st in body["stages"]:
            assert st["move_restriction"] == listed[(body["key"], st["key"])]


def test_the_metadata_follows_stable_keys_and_the_detail_follows_the_name(g):
    responding = stage(g, "cold_leads", "responding")
    pre = stage(g, "active_leads", "under_contract_pre_operation")
    Stage.objects.filter(pk=responding.pk).update(name="Talking")
    Stage.objects.filter(pk=pre.pk).update(name="Pre Dispo")
    found = restrictions(api(g, "user").get(list_url(g)).json())
    assert found[("cold_leads", "responding")] == {**AUTOMATION, "detail": "Leads enter Talking through automation only."}
    assert found[("active_leads", "under_contract_pre_operation")] == HOLD
    # A custom board's stages with the same keys are not restricted.
    custom = Board.objects.create(company=g["c1"], key="custom", name="Custom", kind="sales", position=9)
    for key in ("responding", "under_contract_pre_operation"):
        Stage.objects.create(company=g["c1"], board=custom, key=key, name=key.title())
    found = restrictions(api(g, "user").get(list_url(g)).json())
    assert found[("custom", "responding")] is None and found[("custom", "under_contract_pre_operation")] is None


def test_an_inactive_restricted_stage_keeps_its_restriction_next_to_is_active(g):
    responding = stage(g, "cold_leads", "responding")
    Stage.objects.filter(pk=responding.pk).update(is_active=False)
    st = next(x for x in api(g, "user").get(detail_url(g, "cold_leads")).json()["stages"] if x["key"] == "responding")
    assert st["is_active"] is False and st["move_restriction"]["kind"] == "automation_only"


# --- agreement with the move service -------------------------------------------------------------


def _forms(s):
    """One valid form per supported gate: whatever form is sent, a restricted stage stays refused."""
    return [
        cold_form(s),
        {"gate": "dead", "reason": ids(reason(s, "dead", "sold"))},
        {"gate": "cancelled", "category": ids(category(s, "underwriting")), "reason": ids(creason(s, "underwriting", "other")), "note": "x"},
    ]


def test_every_stage_metadata_agrees_with_the_move_service_from_every_kind_of_origin(g):
    s = g
    client = api(s, "admin")
    lead_id = s["lead"]
    url = reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    listed = restrictions(client.get(list_url(s)).json())
    restricted_codes = {"stage_automation_only", "pre_operation_hold_off"}

    def attempt(origin, target, form=None):
        Lead.objects.filter(pk=lead_id).update(board_id=origin.board_id, stage_id=origin.pk)
        data = {"expected_version": Lead.objects.get(pk=lead_id).version, "board": str(target.board_id), "stage": str(target.pk)}
        if form is not None:
            data["form"] = form
        res = client.post(url, data, format="json")
        return res.status_code, (res.json().get("code") if res.status_code != 200 else None)

    checked = 0
    stages = list(Stage.objects.select_related("board").filter(company=s["c1"]).order_by("board__kind", "board__position", "position"))
    for target in stages:
        meta = listed[(target.board.key, target.key)]
        assert meta == (None if gates.destination_restriction(target) is None else listed[(target.board.key, target.key)])
        origins = [o for o in (next((x for x in stages if x.board_id == target.board_id and x.pk != target.pk), None),
                               next(x for x in stages if x.board_id != target.board_id)) if o is not None]
        for origin in origins:
            status, code = attempt(origin, target)
            if meta is None:
                assert code not in restricted_codes, (target.board.key, target.key, origin.key, code)
            else:
                assert (status, code) == (409, meta["code"]), (target.board.key, target.key, origin.key)
                for form in _forms(s):  # no form gets a lead in
                    assert attempt(origin, target, form) == (409, meta["code"]), (target.key, form["gate"])
            checked += 1
    assert checked >= 2 * len(stages) - 1  # Closed has a single stage


# --- authorization, isolation, queries, schema ------------------------------------------------


def test_metadata_is_read_with_the_board_api_rules_only(g):
    s = g
    # Any member who may see the board reads the same metadata (Read Only too).
    assert restrictions(api(s, "ro").get(list_url(s)).json()) == restrictions(api(s, "admin").get(list_url(s)).json())
    # Operations hidden from a member without the pipeline permission: no metadata about them either.
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["pipeline_operations.view"], effect="deny")
    assert {b["kind"] for b in api(s, "user").get(list_url(s)).json()} == {"sales"}
    # Not a member of c1: nothing.
    assert api(s, "other").get(list_url(s)).status_code == 404
    assert api(s, "other").get(detail_url(s, "cold_leads")).status_code == 404


def test_company_isolation(g):
    s = g
    own = {str(pk) for pk in Stage.objects.filter(company=s["c1"]).values_list("pk", flat=True)}
    body = api(s, "admin").get(list_url(s)).json()
    assert {st["id"] for b in body for st in b["stages"]} == own
    # Another company's board by id: not found from c1.
    foreign = Board.objects.get(company=s["c2"], key="cold_leads")
    res = api(s, "admin").get(reverse("board-detail", kwargs={"company_id": s["c1"].pk, "board_id": foreign.pk}))
    assert res.status_code == 404 and res.json()["code"] == "board_not_found"
    # c2's own stages carry their own metadata.
    found = restrictions(api(s, "other").get(list_url(s, "c2")).json())
    assert found[("cold_leads", "responding")]["kind"] == "automation_only"
    assert found[("active_leads", "under_contract_pre_operation")] == HOLD


def test_query_count_is_unchanged_by_the_metadata(g, django_assert_num_queries, django_assert_max_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    client = api(g, "admin")
    with CaptureQueriesContext(connection) as listed:
        assert client.get(list_url(g)).status_code == 200
    with CaptureQueriesContext(connection) as detailed:
        assert client.get(detail_url(g, "cold_leads")).status_code == 200
    # Flat: the same counts with an extra board of stages (no query per stage or per board).
    extra = Board.objects.create(company=g["c1"], key="extra", name="Extra", kind="sales", position=8)
    for i in range(6):
        Stage.objects.create(company=g["c1"], board=extra, key=f"s{i}", name=f"S{i}", position=i)
    with django_assert_num_queries(len(listed.captured_queries)):
        assert client.get(list_url(g)).status_code == 200
    with django_assert_num_queries(len(detailed.captured_queries)):
        assert client.get(detail_url(g, "cold_leads")).status_code == 200
    with django_assert_max_num_queries(12):  # the board API's existing ceiling
        assert client.get(list_url(g)).status_code == 200


def test_openapi_documents_move_restriction():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    prop = components["Stage"]["properties"]["move_restriction"]
    assert "move_restriction" in components["Stage"]["required"]
    assert prop.get("nullable") is True or any(x.get("type") == "null" for x in prop.get("oneOf", []) + prop.get("anyOf", []))
    restriction = components["MoveRestriction"]
    assert set(restriction["properties"]) == {"kind", "code", "gate", "detail"}
    assert components["Stage"]["properties"]["manual_move"]["type"] == "boolean"
