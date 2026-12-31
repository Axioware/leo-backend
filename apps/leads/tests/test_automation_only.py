"""
Automation-only stages (LEO: Cold Leads Responding and Resurfaced, "AI ONLY"): a manual move into one
is refused with 409 ``stage_automation_only``, plain or gated, from the same board or another; the
board API exposes ``manual_move``; every other destination behaves as before.
"""

import uuid

import pytest
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator

from apps.access.models import MembershipPermission
from apps.leads.models import Lead, LeadGateRecord
from apps.pipelines.automation import AUTOMATION_ONLY_STAGES, manual_move_allowed
from apps.pipelines.models import Board, Stage

from .conftest import api
from .test_move_gates import (  # noqa: F401  (g is a fixture)
    body,
    cancelled,
    category,
    cold,
    cold_form,
    counts,
    creason,
    dead,
    g,
    ids,
    lead_state,
    move_url,
    post,
    reason,
    stage,
)

pytestmark = pytest.mark.django_db

AI_ONLY = ("responding", "resurfaced")


def refused(res, target):
    assert res.status_code == 409, res.json()
    assert res.json() == {
        "detail": f"Leads enter {target.name} through automation only, so the lead was not moved.",
        "code": "stage_automation_only",
        "gate": None,
        "stage": {
            "id": str(target.pk), "board": str(target.board_id), "key": target.key,
            "name": target.name, "manual_move": False,
        },
    }


def into_cold(s, lead_key="lead"):
    """Move the lead into Cold Leads / Unresponsive (version 1 -> 2) through the supported Cold gate."""
    assert post(s, "admin", s[lead_key], cold(s), 1, cold_form(s)).status_code == 200


# --- the policy ----------------------------------------------------------------------------------


def test_the_policy_names_exactly_the_two_ai_only_cold_stages():
    assert AUTOMATION_ONLY_STAGES == {("cold_leads", "responding"), ("cold_leads", "resurfaced")}
    assert not manual_move_allowed("cold_leads", "responding")
    assert not manual_move_allowed("cold_leads", "resurfaced")
    for board_key, stage_key in (("cold_leads", "unresponsive"), ("cold_leads", "nurture"),
                                 ("cold_leads", "offer_made_cold"), ("active_leads", "responding"),
                                 ("dead_leads", "resurfaced")):
        assert manual_move_allowed(board_key, stage_key), (board_key, stage_key)


def test_the_policy_follows_stable_keys_not_names(g):
    s = g
    responding = stage(s, "cold_leads", "responding")
    Stage.objects.filter(pk=responding.pk).update(name="Talking")
    assert not Stage.objects.select_related("board").get(pk=responding.pk).manual_move
    # A custom board with a "responding" stage is not the Cold Leads board.
    custom = Board.objects.create(company=s["c1"], key="custom", name="Custom", kind="sales", position=9)
    other = Stage.objects.create(company=s["c1"], board=custom, key="responding", name="Responding")
    assert other.manual_move


# --- same board ----------------------------------------------------------------------------------


@pytest.mark.parametrize("key", AI_ONLY)
def test_a_plain_same_board_move_into_an_ai_only_stage_is_refused(g, key):
    s = g
    into_cold(s)
    target = stage(s, "cold_leads", key)
    before_counts, before_lead = counts(), lead_state(s["lead"])
    refused(post(s, "admin", s["lead"], target, 2), target)
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead


@pytest.mark.parametrize("key", AI_ONLY)
def test_a_cold_form_does_not_get_a_same_board_move_in(g, key):
    s = g
    into_cold(s)
    target = stage(s, "cold_leads", key)
    before_counts, before_lead = counts(), lead_state(s["lead"])
    refused(post(s, "admin", s["lead"], target, 2, cold_form(s), request_id=str(uuid.uuid4())), target)
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead


# --- cross board ---------------------------------------------------------------------------------


@pytest.mark.parametrize("key", AI_ONLY)
def test_a_plain_cross_board_move_into_an_ai_only_stage_is_refused_not_asked_for_a_form(g, key):
    s = g
    target = stage(s, "cold_leads", key)
    before_counts, before_lead = counts(), lead_state(s["lead"])
    refused(post(s, "admin", s["lead"], target, 1), target)  # not move_form_required
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead


@pytest.mark.parametrize("key", AI_ONLY)
def test_a_cold_form_does_not_get_a_cross_board_move_in(g, key):
    s = g
    target = stage(s, "cold_leads", key)
    before_counts, before_lead = counts(), lead_state(s["lead"])
    refused(post(s, "admin", s["lead"], target, 1, cold_form(s)), target)
    refused(post(s, "admin", s["lead"], target, 1, cold_form(s), request_id=str(uuid.uuid4())), target)
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead
    assert not LeadGateRecord.objects.exists()


@pytest.mark.parametrize("form", [
    {"gate": "dead"}, {"gate": "cancelled"}, {"gate": "under_contract"},
])
def test_no_other_form_gets_a_lead_in_either(g, form):
    s = g
    target = stage(s, "cold_leads", "responding")
    refused(post(s, "admin", s["lead"], target, 1, form), target)


def test_a_dead_lead_cannot_be_resurfaced_by_hand(g):
    s = g
    dead_form = {"gate": "dead", "reason": ids(reason(s, "dead", reason_key(s)))}
    assert post(s, "admin", s["lead"], dead(s), 1, dead_form).status_code == 200
    target = stage(s, "cold_leads", "resurfaced")
    refused(post(s, "admin", s["lead"], target, 2), target)
    refused(post(s, "admin", s["lead"], target, 2, cold_form(s)), target)


def reason_key(s):
    from apps.deal_settings.models import MoveReason

    return MoveReason.objects.filter(company=s["c1"], kind="dead", is_enabled=True).order_by("position").first().key


# --- what stays as it was ------------------------------------------------------------------------


def test_a_lead_automation_put_there_stays_and_can_be_moved_out_by_hand(g):
    s = g
    into_cold(s)
    responding = stage(s, "cold_leads", "responding")
    Lead.objects.filter(pk=s["lead"]).update(stage=responding)  # as the future automation would
    res = post(s, "admin", s["lead"], responding, 2)  # its own stage: a no-op, as for any stage
    assert res.status_code == 200 and res.json()["version"] == 2
    nurture = stage(s, "cold_leads", "nurture")
    res = post(s, "admin", s["lead"], nurture, 2)
    assert res.status_code == 200 and res.json()["version"] == 3 and res.json()["stage"]["id"] == str(nurture.pk)


@pytest.mark.parametrize("key", ["unresponsive", "nurture", "offer_made_cold"])
def test_supported_cold_moves_still_work(g, key):
    s = g
    target = stage(s, "cold_leads", key)
    res = post(s, "admin", s["lead"], target, 1)
    assert res.status_code == 409 and res.json()["code"] == "move_form_required"
    assert res.json()["gate"] == {"key": "cold", "supported": True, "requires": ["cold_reason"]}
    assert "stage" not in res.json()
    res = post(s, "admin", s["lead"], target, 1, cold_form(s))
    assert res.status_code == 200 and res.json()["stage"]["id"] == str(target.pk)


def test_dead_cancelled_ordinary_and_pre_dispo_are_unchanged(g):
    s = g
    # Pre-dispo: refused exactly as before.
    res = post(s, "admin", s["lead"], stage(s, "active_leads", "under_contract_pre_operation"), 1)
    assert res.status_code == 409 and res.json() == {
        "detail": res.json()["detail"], "code": "pre_operation_hold_off",
        "gate": {"key": "pre_operation_hold", "requires": []},
    }
    # Ordinary move.
    res = post(s, "admin", s["lead"], stage(s, "active_leads", "discovery"), 1)
    assert res.status_code == 200 and res.json()["version"] == 2
    # Cancelled still asks for its form, then takes it.
    res = post(s, "admin", s["lead"], cancelled(s), 2)
    assert res.status_code == 409 and res.json()["code"] == "move_form_required" and "stage" not in res.json()
    form = {"gate": "cancelled", "category": ids(category(s, "underwriting")),
            "reason": ids(creason(s, "underwriting", "other")), "note": "Numbers fell apart"}
    assert post(s, "admin", s["lead"], cancelled(s), 2, form).status_code == 200
    # Dead still asks for its form.
    res = post(s, "admin", s["second"], dead(s), 1)
    assert res.status_code == 409 and res.json()["code"] == "move_form_required"
    assert res.json()["gate"]["key"] == "dead"


def test_an_inactive_ai_only_stage_is_still_stage_inactive(g):
    s = g
    target = stage(s, "cold_leads", "responding")
    Stage.objects.filter(pk=target.pk).update(is_active=False)
    res = post(s, "admin", s["lead"], target, 1)
    assert res.status_code == 400 and res.json()["code"] == "stage_inactive"


# --- authorization and company scope come first ------------------------------------------------


def test_authorization_scope_and_version_are_checked_before_the_policy(g):
    s = g
    target = stage(s, "cold_leads", "responding")
    assert post(s, "ro", s["lead"], target, 1).status_code == 403
    assert post(s, "ro", s["lead"], target, 1, cold_form(s)).status_code == 403
    res = post(s, "user", s["open"], target, 1)  # own scope: not the user's lead
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    assert post(s, "admin", s["foreign"], target, 1).status_code == 404  # another company's lead
    assert post(s, "other", s["lead"], target, 1).status_code == 404  # not a member of c1
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    assert post(s, "user", s["lead"], target, 1).status_code == 403
    res = post(s, "admin", s["lead"], target, 7)
    assert res.status_code == 409 and res.json()["code"] == "version_conflict"


def test_another_companys_ai_only_stage_is_not_found(g):
    s = g
    foreign = stage(s, "cold_leads", "responding", company="c2")
    res = api(s, "admin").post(move_url(s, s["lead"]), body(foreign, 1), format="json")
    assert res.status_code == 404 and res.json()["code"] == "board_not_found"
    own_board = stage(s, "cold_leads", "unresponsive")
    data = {"expected_version": 1, "board": str(own_board.board_id), "stage": str(foreign.pk)}
    res = api(s, "admin").post(move_url(s, s["lead"]), data, format="json")
    assert res.status_code == 404 and res.json()["code"] == "stage_not_found"
    # The c2 member is refused in their own company too.
    target = stage(s, "cold_leads", "resurfaced", company="c2")
    refused(post(s, "other", s["foreign"], target, 1, company="c2"), target)


# --- board API -----------------------------------------------------------------------------------


def test_the_board_list_exposes_manual_move(g):
    s = g
    res = api(s, "user").get(reverse("board-list", kwargs={"company_id": s["c1"].pk}))
    assert res.status_code == 200
    flags = {(b["key"], st["key"]): st["manual_move"] for b in res.json() for st in b["stages"]}
    assert {k for k, allowed in flags.items() if not allowed} == {("cold_leads", "responding"), ("cold_leads", "resurfaced")}
    assert flags[("cold_leads", "unresponsive")] is True and flags[("active_leads", "new_leads")] is True
    assert flags[("active_leads", "under_contract_pre_operation")] is True  # a gate refusal, not automation-only
    assert all(isinstance(v, bool) for v in flags.values())


def test_the_board_detail_exposes_manual_move(g):
    s = g
    cold_board = Board.objects.get(company=s["c1"], key="cold_leads")
    res = api(s, "user").get(reverse("board-detail", kwargs={"company_id": s["c1"].pk, "board_id": cold_board.pk}))
    assert res.status_code == 200
    assert {st["key"]: st["manual_move"] for st in res.json()["stages"]} == {
        "unresponsive": True, "nurture": True, "responding": False, "resurfaced": False, "offer_made_cold": True,
    }


def test_board_list_query_count_stays_flat_with_manual_move(g, django_assert_max_num_queries):
    with django_assert_max_num_queries(12):
        assert api(g, "admin").get(reverse("board-list", kwargs={"company_id": g["c1"].pk})).status_code == 200


def test_openapi_documents_manual_move_and_the_refused_stage():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    assert components["Stage"]["properties"]["manual_move"]["type"] == "boolean"
    assert "manual_move" in components["Stage"]["required"]
    assert "stage" in components["MoveBlocked"]["properties"]
    assert "stage" not in components["MoveBlocked"].get("required", [])
    move = schema["paths"]["/api/v1/companies/{company_id}/leads/{lead_id}/move/"]["post"]
    assert "stage_automation_only" in move["responses"]["409"]["description"]
