"""
Stage L1b-1: POST leads/{id}/move/: board / stage validation, stage history plus event in one
transaction, no-ops, versions, permissions, and the move gates (nothing gated is silently allowed).
"""

import pytest
from django.urls import reverse

from apps.access.models import MembershipPermission
from apps.leads import editing, gates
from apps.leads.models import Lead, LeadEvent, LeadStageHistory
from apps.pipelines.models import Board, Stage

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db


def move_url(s, lead_id, company="c1"):
    return reverse("lead-move", kwargs={"company_id": s[company].pk, "lead_id": lead_id})


def stage(s, board_key, stage_key, company="c1"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board_key, key=stage_key)


def move(s, who, lead_id, target, version, company="c1", **extra):
    body = {"expected_version": version, "board": str(target.board_id), "stage": str(target.pk), **extra}
    return api(s, who).post(move_url(s, lead_id, company), body, format="json")


@pytest.fixture
def lead(crm):
    s = crm
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()
    s["open"] = post_lead(s, "admin", first_name="Open").json()
    s["foreign"] = post_lead(s, "other", "c2", first_name="Foreign", assign_to=str(s["other"].pk)).json()
    return s


def test_move_writes_history_and_event_and_bumps_the_version(lead):
    s = lead
    lead_id = s["lead"]["id"]
    before = Lead.objects.get(pk=lead_id)
    target = stage(s, "active_leads", "discovery")
    res = move(s, "user", lead_id, target, 1, reason="Called back")
    assert res.status_code == 200, res.json()
    assert res.json()["version"] == 2 and res.json()["stage"]["id"] == str(target.pk)
    after = Lead.objects.get(pk=lead_id)
    assert after.stage_id == target.pk and after.stage_entered_at > before.stage_entered_at
    history = LeadStageHistory.objects.filter(lead_id=lead_id).order_by("-created_at").first()
    assert (history.from_stage_id, history.to_stage_id, history.board_id) == (before.stage_id, target.pk, target.board_id)
    assert history.reason == "Called back" and history.actor_id == s["user"].pk
    event = LeadEvent.objects.get(lead_id=lead_id, kind="stage_changed")
    assert event.data == {
        "history": str(history.pk), "from_board": str(before.board_id), "from_stage": str(before.stage_id),
        "to_board": str(target.board_id), "to_stage": str(target.pk), "reason": "Called back",
    }


def test_moving_to_the_current_stage_is_a_no_op(lead):
    s = lead
    current = stage(s, "active_leads", "new_leads")
    res = move(s, "admin", s["lead"]["id"], current, 1)
    assert res.status_code == 200 and res.json()["version"] == 1
    assert LeadStageHistory.objects.filter(lead_id=s["lead"]["id"]).count() == 1  # the creation row
    assert not LeadEvent.objects.filter(lead_id=s["lead"]["id"], kind="stage_changed").exists()


def test_ungated_moves_are_allowed_across_boards(lead):
    s = lead
    lead_id, version = s["lead"]["id"], 1
    for board_key, stage_key in [
        ("active_leads", "discovery"), ("active_leads", "contact_made"), ("on_market", "no_contact_made"),
        ("active_leads", "new_leads"),
    ]:
        res = move(s, "admin", lead_id, stage(s, board_key, stage_key), version)
        assert res.status_code == 200, (board_key, stage_key, res.json())
        version += 1


def test_board_and_stage_validation(lead):
    s = lead
    lead_id = s["lead"]["id"]
    discovery = stage(s, "active_leads", "discovery")
    on_market = Board.objects.get(company=s["c1"], key="on_market")
    body = {"expected_version": 1, "board": str(on_market.pk), "stage": str(discovery.pk)}
    res = api(s, "admin").post(move_url(s, lead_id), body, format="json")
    assert res.status_code == 400 and res.json()["code"] == "stage_not_on_board"

    foreign = stage(s, "active_leads", "discovery", company="c2")
    res = move(s, "admin", lead_id, foreign, 1)
    assert res.status_code == 404 and res.json()["code"] == "board_not_found"
    body = {"expected_version": 1, "board": str(discovery.board_id), "stage": str(foreign.pk)}
    res = api(s, "admin").post(move_url(s, lead_id), body, format="json")
    assert res.status_code == 404 and res.json()["code"] == "stage_not_found"
    for bad in ({"expected_version": 1, "board": "x", "stage": str(discovery.pk)}, {"board": str(discovery.board_id)},
                {"expected_version": 1, "board": str(discovery.board_id), "stage": str(discovery.pk), "extra": 1}):
        assert api(s, "admin").post(move_url(s, lead_id), bad, format="json").status_code == 400
    Stage.objects.filter(pk=discovery.pk).update(is_active=False)
    res = move(s, "admin", lead_id, discovery, 1)
    assert res.status_code == 400 and res.json()["code"] == "stage_inactive"
    assert Lead.objects.get(pk=lead_id).version == 1


def test_a_board_kind_the_member_cannot_view_is_not_found(lead):
    s = lead
    MembershipPermission.objects.create(
        membership=s["user"], permission=s["catalog"]["pipeline_sales.view"], effect="deny",
    )
    res = move(s, "user", s["lead"]["id"], stage(s, "on_market", "contact_made"), 1)
    assert res.status_code == 404 and res.json()["code"] == "board_not_found"


def test_view_permissions_are_not_write_permissions(lead):
    s = lead
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    res = move(s, "user", s["lead"]["id"], stage(s, "active_leads", "discovery"), 1)
    assert res.status_code == 403
    assert move(s, "ro", s["lead"]["id"], stage(s, "active_leads", "discovery"), 1).status_code == 403


def test_scope_tenancy_and_versions(lead):
    s = lead
    discovery = stage(s, "active_leads", "discovery")
    assert move(s, "user", s["open"]["id"], discovery, 1).status_code == 404
    assert move(s, "admin", s["foreign"]["id"], discovery, 1).status_code == 404
    assert move(s, "other", s["lead"]["id"], stage(s, "active_leads", "discovery", "c2"), 1, company="c1").status_code == 404
    res = move(s, "admin", s["lead"]["id"], discovery, 3)
    assert res.status_code == 409 and res.json() == {
        "detail": res.json()["detail"], "code": "version_conflict", "current_version": 1,
    }


GATED = [
    (("active_leads", "due_dilligence"), "comping", ["asking_price", "timeframe", "underwriter"]),
    (("active_leads", "offer_ready"), "offer_ready", ["comps", "arv", "cash_mao", "novation_mao", "notes"]),
    (("active_leads", "offers_made"), "offers_made", ["deal_type", "offer_amount"]),
]
# D2.2c-2 Phase 2: supported gates; without their form the move is refused with move_form_required.
# D2.2c-3 H3: the Under Contract hand-off too (the lead comes from a Sales board here).
FORM_GATED = [
    (("under_contract", "under_contract"), "under_contract",
     ["deal_type", "contract_price", "projected_fee", "operation_rep", "tc"]),
    (("under_contract", "agent_needed"), "under_contract",
     ["deal_type", "contract_price", "projected_fee", "operation_rep", "tc"]),
    (("cold_leads", "unresponsive"), "cold", ["cold_reason"]),
    (("dead_leads", "dead"), "dead", ["dead_reason"]),
    (("dead_leads", "sold"), "dead", ["dead_reason"]),
    (("canceled_and_stuck", "cancelled"), "cancelled", ["cancellation_reason"]),
]


@pytest.mark.parametrize("target,key,requires", GATED)
def test_gated_moves_are_refused_with_their_requirements(lead, target, key, requires):
    s = lead
    res = move(s, "admin", s["lead"]["id"], stage(s, *target), 1)
    assert res.status_code == 409, res.json()
    assert res.json()["code"] == "move_form_unavailable"
    assert res.json()["gate"] == {"key": key, "requires": requires}
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.version == 1 and row.stage.key == "new_leads"
    assert LeadStageHistory.objects.filter(lead_id=row.pk).count() == 1


@pytest.mark.parametrize("target,key,requires", FORM_GATED)
def test_supported_gates_without_their_form_are_refused(lead, target, key, requires):
    s = lead
    res = move(s, "admin", s["lead"]["id"], stage(s, *target), 1)
    assert res.status_code == 409, res.json()
    assert res.json()["code"] == "move_form_required"
    assert res.json()["gate"] == {"key": key, "supported": True, "requires": requires}
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.version == 1 and row.stage.key == "new_leads"
    assert LeadStageHistory.objects.filter(lead_id=row.pk).count() == 1


def test_pre_operation_is_refused_while_the_hold_is_off(lead):
    s = lead
    res = move(s, "admin", s["lead"]["id"], stage(s, "active_leads", "under_contract_pre_operation"), 1)
    assert res.status_code == 409 and res.json()["code"] == "pre_operation_hold_off"
    assert res.json()["gate"] == {"key": "pre_operation_hold", "requires": []}


def test_moves_inside_gated_boards_and_into_ungated_operations_stages(lead):
    """A board gate applies on entering the board; stages inside it (and other operations stages) are free."""
    s = lead
    lead_id = s["lead"]["id"]
    # Place the lead on the cold board directly (as a future cold form would), then move inside it.
    cold = stage(s, "cold_leads", "unresponsive")
    Lead.objects.filter(pk=lead_id).update(board=cold.board, stage=cold)
    assert move(s, "admin", lead_id, stage(s, "cold_leads", "nurture"), 1).status_code == 200
    uc = stage(s, "under_contract", "under_contract")
    Lead.objects.filter(pk=lead_id).update(board=uc.board, stage=uc, version=5)
    assert move(s, "admin", lead_id, stage(s, "under_contract", "in_escrow"), 5).status_code == 200
    assert move(s, "admin", lead_id, stage(s, "canceled_and_stuck", "stuck"), 6).status_code == 200
    assert move(s, "admin", lead_id, stage(s, "closed", "closed"), 7).status_code == 200


def test_a_supported_gate_asks_for_its_form(lead, monkeypatch):
    """
    The registry is the switch: a supported gate is no longer move_form_unavailable, but a move
    without its form is still refused (move_form_required). D2.2c-2 Phase 2 replaced "supported lets
    the move through" with this; the forms themselves are tested in test_move_gates.py.
    """
    s = lead
    monkeypatch.setitem(gates.STAGE_GATES, ("active_leads", "offers_made"),
                        gates.Gate("offers_made", ("deal_type", "offer_amount"), supported=True))
    res = move(s, "admin", s["lead"]["id"], stage(s, "active_leads", "offers_made"), 1)
    assert res.status_code == 409 and res.json()["code"] == "move_form_required"


def test_failed_event_write_rolls_back_history_and_lead(lead, monkeypatch):
    s = lead
    monkeypatch.setattr(editing, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    client = api(s, "admin")
    client.raise_request_exception = False
    target = stage(s, "active_leads", "discovery")
    body = {"expected_version": 1, "board": str(target.board_id), "stage": str(target.pk)}
    assert client.post(move_url(s, s["lead"]["id"]), body, format="json").status_code == 500
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.version == 1 and row.stage.key == "new_leads"
    assert LeadStageHistory.objects.filter(lead_id=row.pk).count() == 1
