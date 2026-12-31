"""
Stage D2.2c-2 Phase 2: gated move submissions (POST leads/{id}/move/ with ``form``) and the gate record.

Cold, Dead and Cancelled forms (each requiredness rule and field code), the gate protocol
(move_form_required, gate_mismatch, reason_not_allowed, unknown_field, unsupported gates unchanged),
permissions, tenancy and the under-lock re-checks, versions, atomic rollback of every write,
append-only records and their model rules, and idempotency (replay, request_id_conflict, the
fingerprint, and the once-only re-run after a unique-index race). Concurrency is PostgreSQL-only
(``pg/test_pg_move_gates.py``).
"""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator

from apps.access import resolver
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AppendOnlyViolation, MembershipPermission
from apps.accounts.models import Company, CompanyMembership
from apps.deal_settings.defaults import ensure_default_move_options
from apps.deal_settings.models import CancellationCategory, CancellationReason, MoveReason
from apps.leads import editing, move_gates, notes
from apps.leads.models import Lead, LeadEvent, LeadGateRecord, LeadNote, LeadSeat, LeadStageHistory
from apps.pipelines.models import Stage

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db


# --- helpers -----------------------------------------------------------------------------------


def move_url(s, lead_id, company="c1"):
    return reverse("lead-move", kwargs={"company_id": s[company].pk, "lead_id": lead_id})


def stage(s, board_key, stage_key, company="c1"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board_key, key=stage_key)


def body(target, version, form=None, **extra):
    data = {"expected_version": version, "board": str(target.board_id), "stage": str(target.pk), **extra}
    if form is not None:
        data["form"] = form
    return data


def post(s, who, lead_id, target, version, form=None, company="c1", **extra):
    return api(s, who).post(move_url(s, lead_id, company), body(target, version, form, **extra), format="json")


def cold(s, company="c1"):
    return stage(s, "cold_leads", "unresponsive", company)


def dead(s, company="c1"):
    return stage(s, "dead_leads", "dead", company)


def cancelled(s, company="c1"):
    return stage(s, "canceled_and_stuck", "cancelled", company)


def reason(s, kind, key, company="c1"):
    return MoveReason.objects.get(company=s[company], kind=kind, key=key)


def category(s, key, company="c1"):
    return CancellationCategory.objects.get(company=s[company], key=key)


def creason(s, category_key, key, company="c1"):
    return CancellationReason.objects.get(company=s[company], category__key=category_key, key=key)


def ids(row):
    return str(row.pk)


def counts():
    return (
        LeadNote.objects.count(), LeadStageHistory.objects.count(), LeadGateRecord.objects.count(),
        LeadEvent.objects.count(), LeadSeat.objects.count(),
    )


def lead_state(lead_id):
    row = Lead.objects.get(pk=lead_id)
    return row.version, row.board_id, row.stage_id, row.stage_entered_at


def fields(res):
    assert res.status_code == 400, res.json()
    assert res.json()["code"] == "move_form_invalid", res.json()
    return {name: [e["code"] for e in errors] for name, errors in res.json()["fields"].items()}


@pytest.fixture
def g(crm):
    s = crm
    for key in ("c1", "c2"):
        ensure_default_move_options(s[key])
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()["id"]
    s["second"] = post_lead(s, "admin", first_name="Sam", assign_to=str(s["user"].pk)).json()["id"]
    s["open"] = post_lead(s, "admin", first_name="Open").json()["id"]
    s["foreign"] = post_lead(s, "other", "c2", first_name="Foreign", assign_to=str(s["other"].pk)).json()["id"]
    return s


def cold_form(s, key="low_equity"):
    return {"gate": "cold", "reason": ids(reason(s, "cold", key))}


# --- Cold ----------------------------------------------------------------------------------------


def test_a_cold_move_with_its_reason_records_everything_in_one_go(g):
    s = g
    before, target, chosen = Lead.objects.get(pk=s["lead"]), cold(s), reason(s, "cold", "price_too_high")
    notes_before = LeadNote.objects.count()
    res = post(s, "user", s["lead"], target, 1, {"gate": "cold", "reason": ids(chosen)})
    assert res.status_code == 200, res.json()
    assert "Idempotent-Replay" not in res
    assert res.json()["version"] == 2 and res.json()["stage"]["id"] == str(target.pk)
    lead = Lead.objects.get(pk=s["lead"])
    assert (lead.board_id, lead.stage_id) == (target.board_id, target.pk)
    history = LeadStageHistory.objects.filter(lead=lead).order_by("-created_at").first()
    assert (history.from_stage_id, history.to_stage_id, history.reason) == (before.stage_id, target.pk, "")
    record = LeadGateRecord.objects.get(lead=lead)
    assert record.history_id == history.pk and record.gate == "cold"
    assert (record.move_reason_id, record.move_reason_kind) == (chosen.pk, "cold")
    assert (record.option_key, record.option_label) == ("price_too_high", "Price too high")
    assert (record.cancellation_category_id, record.cancellation_reason_id, record.note_id, record.deal_id) == (None,) * 4
    assert (record.category_key, record.category_label) == ("", "")
    assert record.request_id is None and len(record.request_fingerprint) == 64
    assert (record.source, record.actor_id, record.operator_id) == ("api", s["user"].pk, None)
    event = LeadEvent.objects.get(lead=lead, kind="stage_changed")
    assert event.data == {
        "history": str(history.pk), "from_board": str(before.board_id), "from_stage": str(before.stage_id),
        "to_board": str(target.board_id), "to_stage": str(target.pk), "reason": "", "gate_record": str(record.pk),
    }
    assert LeadNote.objects.count() == notes_before  # cold has no note
    assert not LeadEvent.objects.filter(lead=lead, kind="note_added").exists()


@pytest.mark.parametrize("value,code", [
    (None, "required"), ("", "required"), ("not-a-uuid", "invalid"), (17, "invalid"), (["x"], "invalid"),
])
def test_the_cold_reason_is_required_and_well_formed(g, value, code):
    s = g
    form = {"gate": "cold"} if value is None else {"gate": "cold", "reason": value}
    assert fields(post(s, "admin", s["lead"], cold(s), 1, form)) == {"reason": [code]}
    if value is None:
        assert fields(post(s, "admin", s["lead"], cold(s), 1, {"gate": "cold", "reason": None})) == {"reason": ["required"]}


def test_cold_takes_no_note_and_no_campaign_or_bot_control(g):
    s = g
    for extra in ({"note": "hello"}, {"note": ""}, {"campaign": "x"}, {"bot": True}, {"let_the_bot_answer": True}):
        res = post(s, "admin", s["lead"], cold(s), 1, {**cold_form(s), **extra})
        assert res.status_code == 400 and res.json()["code"] == "unknown_field", extra
        assert next(iter(extra)) in res.json()["detail"]


def test_the_cold_reason_must_be_a_cold_reason_of_this_company_and_enabled(g):
    s = g
    wrong_kind = reason(s, "dead", "spam")
    foreign = reason(s, "cold", "low_equity", "c2")
    for option, code in ((wrong_kind, "option_not_found"), (foreign, "option_not_found")):
        assert fields(post(s, "admin", s["lead"], cold(s), 1, {"gate": "cold", "reason": ids(option)})) == {"reason": [code]}
    assert fields(post(s, "admin", s["lead"], cold(s), 1, {"gate": "cold", "reason": str(uuid.uuid4())})) == {
        "reason": ["option_not_found"]}
    MoveReason.objects.filter(pk=reason(s, "cold", "not_ready").pk).update(is_enabled=False)
    assert fields(post(s, "admin", s["lead"], cold(s), 1, cold_form(s, "not_ready"))) == {"reason": ["option_disabled"]}


# --- Dead ----------------------------------------------------------------------------------------


def test_a_dead_move_without_a_note(g):
    s = g
    chosen = reason(s, "dead", "wrong_number")
    res = post(s, "user", s["lead"], dead(s), 1, {"gate": "dead", "reason": ids(chosen)})
    assert res.status_code == 200, res.json()
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert (record.gate, record.move_reason_id, record.move_reason_kind, record.note_id) == ("dead", chosen.pk, "dead", None)
    assert (record.option_key, record.option_label) == ("wrong_number", "Wrong Number")
    assert not LeadNote.objects.filter(lead_id=s["lead"]).exists()


def test_a_dead_move_with_a_note_stores_an_ordinary_lead_note(g):
    s = g
    res = post(s, "user", s["lead"], dead(s), 1, {"gate": "dead", "reason": ids(reason(s, "dead", "spam")), "note": "  Robocall  "})
    assert res.status_code == 200, res.json()
    note = LeadNote.objects.get(lead_id=s["lead"])
    assert (note.body, note.author_id, note.pinned, note.deleted_at) == ("Robocall", s["user"].pk, False, None)
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert record.note_id == note.pk
    added = LeadEvent.objects.get(lead_id=s["lead"], kind="note_added")
    assert added.data == {"note": str(note.pk), "pinned": False}  # identifiers only, never the text
    assert "Robocall" not in str(LeadEvent.objects.filter(lead_id=s["lead"]).values_list("data", flat=True))
    # It is a lead note like any other: listed by the notes endpoint.
    listed = api(s, "user").get(reverse("lead-notes", kwargs={"company_id": s["c1"].pk, "lead_id": s["lead"]})).json()
    assert [n["id"] for n in listed["results"]] == [str(note.pk)]


@pytest.mark.parametrize("note", [None, "", "   \n "])
def test_an_empty_dead_note_is_no_note(g, note):
    s = g
    res = post(s, "admin", s["lead"], dead(s), 1, {"gate": "dead", "reason": ids(reason(s, "dead", "spam")), "note": note})
    assert res.status_code == 200, res.json()
    assert LeadGateRecord.objects.get(lead_id=s["lead"]).note_id is None
    assert not LeadNote.objects.filter(lead_id=s["lead"]).exists()


def test_dead_note_length_and_type(g):
    s = g
    form = {"gate": "dead", "reason": ids(reason(s, "dead", "spam"))}
    assert fields(post(s, "admin", s["lead"], dead(s), 1, {**form, "note": "x" * 10_001})) == {"note": ["too_long"]}
    assert fields(post(s, "admin", s["lead"], dead(s), 1, {**form, "note": 5})) == {"note": ["invalid"]}
    assert fields(post(s, "admin", s["lead"], dead(s), 1, {"gate": "dead", "note": 5})) == {"note": ["invalid"], "reason": ["required"]}
    res = post(s, "admin", s["lead"], dead(s), 1, {**form, "note": " " + "x" * 10_000 + " "})
    assert res.status_code == 200 and len(LeadNote.objects.get(lead_id=s["lead"]).body) == 10_000
    assert move_gates.NOTE_MAX == notes.MAX_BODY


def test_every_dead_column_is_the_dead_gate_and_a_cold_reason_is_not_a_dead_reason(g):
    s = g
    sold = stage(s, "dead_leads", "sold")
    assert fields(post(s, "admin", s["lead"], sold, 1, {"gate": "dead", "reason": ids(reason(s, "cold", "low_equity"))})) == {
        "reason": ["option_not_found"]}
    assert post(s, "admin", s["lead"], sold, 1, {"gate": "dead", "reason": ids(reason(s, "dead", "sold"))}).status_code == 200


def test_dead_refuses_unknown_fields(g):
    s = g
    res = post(s, "admin", s["lead"], dead(s), 1, {"gate": "dead", "reason": ids(reason(s, "dead", "spam")), "category": "x"})
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"


# --- Cancelled -----------------------------------------------------------------------------------


def test_a_cancelled_move_with_category_and_reason(g):
    s = g
    cat, chosen = category(s, "seller_issues"), creason(s, "seller_issues", "seller_owes_too_much")
    res = post(s, "user", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(cat), "reason": ids(chosen)})
    assert res.status_code == 200, res.json()
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert (record.gate, record.cancellation_category_id, record.cancellation_reason_id) == ("cancelled", cat.pk, chosen.pk)
    assert (record.move_reason_id, record.move_reason_kind, record.note_id) == (None, None, None)
    assert (record.category_key, record.category_label) == ("seller_issues", "Seller Issues")
    assert (record.option_key, record.option_label) == ("seller_owes_too_much", "Seller owes too much")


def test_other_requires_a_note(g):
    s = g
    cat, other = category(s, "underwriting"), creason(s, "underwriting", "other")
    form = {"gate": "cancelled", "category": ids(cat), "reason": ids(other)}
    for note in (None, "", "  "):
        assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {**form, "note": note})) == {"note": ["required"]}
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, form)) == {"note": ["required"]}
    res = post(s, "admin", s["lead"], cancelled(s), 1, {**form, "note": "Numbers were off"})
    assert res.status_code == 200, res.json()
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert record.note.body == "Numbers were off" and record.option_key == "other"


def test_a_non_other_reason_takes_an_optional_note(g):
    s = g
    cat, chosen = category(s, "underwriting"), creason(s, "underwriting", "underestimated_rehab_budget")
    res = post(s, "admin", s["lead"], cancelled(s), 1,
               {"gate": "cancelled", "category": ids(cat), "reason": ids(chosen), "note": "Roof"})
    assert res.status_code == 200 and LeadGateRecord.objects.get(lead_id=s["lead"]).note.body == "Roof"


@pytest.mark.parametrize("extra", [{}, {"reason": None}, {"reason": ""}, {"note": "Lien"}, {"reason": None, "note": None}])
def test_title_issues_takes_no_reason_and_an_optional_note(g, extra):
    s = g
    res = post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(category(s, "title_issues")), **extra})
    assert res.status_code == 200, res.json()
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert record.cancellation_reason_id is None and (record.option_key, record.option_label) == ("", "")
    assert (record.category_key, record.category_label) == ("title_issues", "Title Issues")
    assert (record.note_id is not None) is ("note" in extra and extra["note"] is not None)


def test_title_issues_refuses_a_reason(g):
    s = g
    form = {"gate": "cancelled", "category": ids(category(s, "title_issues")),
            "reason": ids(creason(s, "underwriting", "other"))}
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, form)) == {"reason": ["not_allowed"]}


def test_a_category_with_reasons_requires_one(g):
    s = g
    for extra in ({}, {"reason": None}, {"reason": ""}):
        form = {"gate": "cancelled", "category": ids(category(s, "seller_issues")), **extra}
        assert fields(post(s, "admin", s["lead"], cancelled(s), 1, form)) == {"reason": ["required"]}


def test_a_category_whose_reasons_are_all_disabled_requires_none_and_refuses_one(g):
    s = g
    cat = category(s, "seller_not_disclosing")
    CancellationReason.objects.filter(category=cat).update(is_enabled=False)
    with_reason = {"gate": "cancelled", "category": ids(cat), "reason": ids(creason(s, "seller_not_disclosing", "other"))}
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, with_reason)) == {"reason": ["not_allowed"]}
    assert post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(cat)}).status_code == 200


def test_cancellation_category_rules(g):
    s = g
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled"})) == {"category": ["required"]}
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": "nope"})) == {"category": ["invalid"]}
    foreign = category(s, "underwriting", "c2")
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(foreign)})) == {
        "category": ["option_not_found"]}
    CancellationCategory.objects.filter(pk=category(s, "title_issues").pk).update(is_enabled=False)
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(category(s, "title_issues"))})) == {
        "category": ["option_disabled"]}


def test_cancellation_reason_rules(g):
    s = g
    cat = category(s, "underwriting")
    base = {"gate": "cancelled", "category": ids(cat)}
    other_category = creason(s, "seller_issues", "seller_owes_too_much")
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {**base, "reason": ids(other_category)})) == {
        "reason": ["option_wrong_category"]}
    foreign = creason(s, "underwriting", "other", "c2")
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {**base, "reason": ids(foreign)})) == {"reason": ["option_not_found"]}
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {**base, "reason": 3})) == {"reason": ["invalid"]}
    disabled = creason(s, "underwriting", "overestimated_arv_list_price")
    CancellationReason.objects.filter(pk=disabled.pk).update(is_enabled=False)
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {**base, "reason": ids(disabled)})) == {"reason": ["option_disabled"]}


def test_all_field_errors_are_reported_at_once(g):
    s = g
    assert fields(post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "reason": "x", "note": 1})) == {
        "category": ["required"], "note": ["invalid"], "reason": ["invalid"]}


def test_cancelled_is_gated_from_another_board_too(g):
    s = g
    uc = stage(s, "under_contract", "in_escrow")
    Lead.objects.filter(pk=s["lead"]).update(board_id=uc.board_id, stage_id=uc.pk)
    res = post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(category(s, "title_issues"))})
    assert res.status_code == 200, res.json()


# --- protocol ------------------------------------------------------------------------------------


def test_a_form_for_a_move_without_a_gate_is_a_mismatch(g):
    s = g
    for target in (stage(s, "active_leads", "discovery"), stage(s, "active_leads", "new_leads")):  # ungated; the current stage
        res = post(s, "admin", s["lead"], target, 1, cold_form(s))
        assert res.status_code == 409 and res.json()["code"] == "gate_mismatch", target.key
        assert res.json()["gate"] is None
    assert lead_state(s["lead"])[0] == 1


def test_a_form_for_another_gate_is_a_mismatch_with_the_servers_gate(g):
    s = g
    res = post(s, "admin", s["lead"], cold(s), 1, {"gate": "dead", "reason": ids(reason(s, "dead", "spam"))})
    assert res.status_code == 409 and res.json()["code"] == "gate_mismatch"
    assert res.json()["gate"] == {"key": "cold", "supported": True, "requires": ["cold_reason"]}


@pytest.mark.parametrize("claim,code", [(None, "required"), ("", "required"), (3, "invalid"), (["cold"], "invalid")])
def test_the_forms_gate_is_required(g, claim, code):
    s = g
    form = {"reason": ids(reason(s, "cold", "low_equity"))}
    if claim is not None:
        form["gate"] = claim
    assert fields(post(s, "admin", s["lead"], cold(s), 1, form)) == {"gate": [code]}


def test_unsupported_gates_are_refused_as_before_even_with_a_form(g):
    s = g
    for target, code, key in (
        (stage(s, "active_leads", "offers_made"), "move_form_unavailable", "offers_made"),  # under_contract: supported (H3)
        (stage(s, "active_leads", "under_contract_pre_operation"), "pre_operation_hold_off", "pre_operation_hold"),
    ):
        res = post(s, "admin", s["lead"], target, 1, {"gate": key})
        assert res.status_code == 409 and res.json()["code"] == code, key
        assert set(res.json()["gate"]) == {"key", "requires"} and res.json()["gate"]["key"] == key


def test_a_top_level_reason_is_refused_with_a_form(g):
    s = g
    res = post(s, "admin", s["lead"], cold(s), 1, cold_form(s), reason="Called")
    assert res.status_code == 400 and res.json()["code"] == "reason_not_allowed"
    # Blank (trimmed) is fine.
    assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s), reason="  ").status_code == 200


def test_malformed_bodies(g):
    s = g
    for form in ([1], "cold", 5, True):
        res = post(s, "admin", s["lead"], cold(s), 1, form)
        assert res.status_code == 400 and res.json()["code"] == "invalid_request", form
        assert "form" in res.json()["fields"]
    res = post(s, "admin", s["lead"], stage(s, "active_leads", "discovery"), 1, request_id=str(uuid.uuid4()))
    assert res.status_code == 400 and res.json()["code"] == "invalid_request" and "request_id" in res.json()["fields"]
    res = post(s, "admin", s["lead"], cold(s), 1, cold_form(s), request_id="nope")
    assert res.status_code == 400 and "request_id" in res.json()["fields"]
    res = post(s, "admin", s["lead"], cold(s), 1, cold_form(s), color="red")
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"
    assert lead_state(s["lead"])[0] == 1


def test_a_null_form_is_no_form(g):
    s = g
    res = api(s, "admin").post(move_url(s, s["lead"]), {**body(cold(s), 1), "form": None}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "move_form_required"


def test_ungated_moves_are_unchanged(g):
    s = g
    target = stage(s, "active_leads", "discovery")
    res = post(s, "admin", s["lead"], target, 1, reason="Called back")
    assert res.status_code == 200 and res.json()["version"] == 2
    assert not LeadGateRecord.objects.exists()
    event = LeadEvent.objects.get(lead_id=s["lead"], kind="stage_changed")
    assert "gate_record" not in event.data and event.data["reason"] == "Called back"


def test_moving_within_the_cold_board_needs_no_form(g):
    s = g
    assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s)).status_code == 200
    nurture = stage(s, "cold_leads", "nurture")
    assert post(s, "admin", s["lead"], nurture, 2).status_code == 200
    res = post(s, "admin", s["lead"], stage(s, "cold_leads", "unresponsive"), 3, cold_form(s))
    assert res.status_code == 409 and res.json()["code"] == "gate_mismatch" and res.json()["gate"] is None


# --- permissions, tenancy, versions --------------------------------------------------------------


def test_read_only_and_denied_members_cannot_submit(g):
    s = g
    assert post(s, "ro", s["lead"], cold(s), 1, cold_form(s)).status_code == 403
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    assert post(s, "user", s["lead"], cold(s), 1, cold_form(s)).status_code == 403
    assert lead_state(s["lead"])[0] == 1 and not LeadGateRecord.objects.exists()


def test_tenancy_and_scope(g):
    s = g
    assert post(s, "admin", s["foreign"], cold(s), 1, cold_form(s)).status_code == 404  # another company's lead
    res = post(s, "user", s["open"], cold(s), 1, cold_form(s))  # own scope: not the user's lead
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    assert post(s, "other", s["lead"], cold(s), 1, cold_form(s), company="c1").status_code == 404  # not a member
    # The c2 member's own lead, through c2, with c1's option ids: the option is not found there.
    res = post(s, "other", s["foreign"], cold(s, "c2"), 1, cold_form(s), company="c2")
    assert fields(res) == {"reason": ["option_not_found"]}


def test_a_stale_version_is_a_conflict(g):
    s = g
    res = post(s, "admin", s["lead"], cold(s), 7, cold_form(s))
    assert res.status_code == 409 and res.json() == {
        "detail": res.json()["detail"], "code": "version_conflict", "current_version": 1}


def test_a_suspended_company_is_refused(g):
    s = g
    Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED)
    assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s)).status_code == 403


def _service(s, who, lead_id, target, version, form, request_id=None, effective=None):
    membership = CompanyMembership.objects.get(pk=s[who].pk)
    effective = effective or resolver.get_effective(membership)
    return editing.move_lead(Actor.api(membership), s["c1"].pk, effective, lead_id, version,
                             target.board_id, target.pk, "", form=form, request_id=request_id)


def test_permissions_are_re_read_under_the_company_lock(g):
    """A stale request-time permission set (demotion, override, removal committed first) is not trusted."""
    s = g
    stale = resolver.get_effective(CompanyMembership.objects.get(pk=s["user"].pk))
    CompanyMembership.objects.filter(pk=s["user"].pk).update(access_level="read_only")
    with pytest.raises(AccessDenied) as caught:
        _service(s, "user", s["lead"], cold(s), 1, cold_form(s), effective=stale)
    assert caught.value.code == "not_authorized"
    CompanyMembership.objects.filter(pk=s["user"].pk).update(access_level="user")
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    with pytest.raises(AccessDenied):
        _service(s, "user", s["lead"], cold(s), 1, cold_form(s), effective=stale)
    MembershipPermission.objects.filter(membership=s["user"]).delete()
    CompanyMembership.objects.filter(pk=s["user"].pk).update(status=CompanyMembership.Status.REMOVED)
    with pytest.raises(AccessDenied):
        _service(s, "user", s["lead"], cold(s), 1, cold_form(s), effective=stale)
    assert lead_state(s["lead"])[0] == 1 and not LeadGateRecord.objects.exists()


def test_suspension_is_re_read_under_the_company_lock(g):
    s = g
    Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED)
    with pytest.raises(AccessDenied) as caught:
        _service(s, "admin", s["lead"], cold(s), 1, cold_form(s))
    assert caught.value.code == "company_suspended"


def test_the_re_read_permission_set_decides_visibility(g):
    """Scope comes from the permission set read under the lock: a revoked 'every lead' scope is honoured."""
    s = g
    grant = MembershipPermission.objects.create(
        membership=s["user"], permission=s["catalog"]["leads.scope"], effect="grant", value="all",
    )
    stale = resolver.get_effective(CompanyMembership.objects.get(pk=s["user"].pk))
    assert stale.allows("leads.scope", "all")
    grant.delete()
    with pytest.raises(AccessValidationError) as caught:
        _service(s, "user", s["open"], cold(s), 1, cold_form(s), effective=stale)
    assert caught.value.code == "lead_not_found" and lead_state(s["open"])[0] == 1


# --- atomicity -----------------------------------------------------------------------------------


def _boom(*args, **kwargs):
    raise RuntimeError("boom")


def _dead_with_note(s):
    return {"gate": "dead", "reason": ids(reason(s, "dead", "spam")), "note": "Gone"}


@pytest.mark.parametrize("patch", ["note", "history", "record", "lead", "stage_event", "note_event"])
def test_a_failed_write_leaves_everything_unchanged(g, monkeypatch, patch):
    s = g
    before_counts, before_lead = counts(), lead_state(s["lead"])
    real_event = editing._event
    if patch == "note":
        monkeypatch.setattr(LeadNote, "save", _boom)
    elif patch == "history":
        monkeypatch.setattr(LeadStageHistory, "save", _boom)
    elif patch == "record":
        monkeypatch.setattr(LeadGateRecord, "save", _boom)
    elif patch == "lead":
        monkeypatch.setattr(editing, "_save", _boom)
    else:
        kind = "stage_changed" if patch == "stage_event" else "note_added"
        monkeypatch.setattr(editing, "_event", lambda lead, actor, k, **d: _boom() if k == kind else real_event(lead, actor, k, **d))
    client = api(s, "admin")
    client.raise_request_exception = False
    res = client.post(move_url(s, s["lead"]), body(dead(s), 1, _dead_with_note(s), request_id=str(uuid.uuid4())), format="json")
    assert res.status_code == 500
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead


def test_a_refusal_writes_nothing(g):
    s = g
    before_counts, before_lead = counts(), lead_state(s["lead"])
    form = {"gate": "cancelled", "category": ids(category(s, "underwriting")), "reason": ids(creason(s, "underwriting", "other"))}
    assert post(s, "admin", s["lead"], cancelled(s), 1, form, request_id=str(uuid.uuid4())).status_code == 400
    assert counts() == before_counts and lead_state(s["lead"]) == before_lead


def test_no_deal_and_no_seat_is_written(g):
    s = g
    from apps.deals.models import Deal

    seats = LeadSeat.objects.count()
    assert post(s, "admin", s["lead"], cancelled(s), 1, {"gate": "cancelled", "category": ids(category(s, "title_issues"))}).status_code == 200
    assert Deal.objects.count() == 0 and LeadSeat.objects.count() == seats


# --- the record: append-only and model rules -------------------------------------------------------


@pytest.fixture
def recorded(g):
    s = g
    assert post(s, "admin", s["lead"], dead(s), 1, _dead_with_note(s)).status_code == 200
    s["record"] = LeadGateRecord.objects.get(lead_id=s["lead"])
    return s


def test_the_record_is_append_only(recorded):
    record = recorded["record"]
    record.option_label = "Changed"
    with pytest.raises(AppendOnlyViolation):
        record.save()
    with pytest.raises(AppendOnlyViolation):
        LeadGateRecord.objects.filter(pk=record.pk).update(option_label="Changed")
    with pytest.raises(AppendOnlyViolation):
        LeadGateRecord.objects.filter(pk=record.pk).delete()
    with pytest.raises(AppendOnlyViolation):
        LeadGateRecord.objects.bulk_update([record], ["option_label"])
    with pytest.raises(AppendOnlyViolation):
        record.delete()
    assert LeadGateRecord.objects.get(pk=record.pk).option_label == "Spam"


def test_renaming_or_disabling_an_option_leaves_the_snapshot(recorded):
    s = recorded
    MoveReason.objects.filter(pk=s["record"].move_reason_id).update(label="Junk", is_enabled=False)
    record = LeadGateRecord.objects.get(pk=s["record"].pk)
    assert (record.option_key, record.option_label) == ("spam", "Spam") and record.move_reason.label == "Junk"


def test_the_records_note_and_history_are_protected(recorded):
    s = recorded
    from django.db.models import ProtectedError

    with pytest.raises(ProtectedError):
        LeadNote.objects.filter(pk=s["record"].note_id).delete()
    # Soft deletion follows the ordinary note rules; the record keeps pointing at the row.
    LeadNote.objects.filter(pk=s["record"].note_id).update(deleted_at=s["record"].created_at)
    assert LeadGateRecord.objects.get(pk=s["record"].pk).note_id == s["record"].note_id


def _record(s, history, **fields):
    values = dict(company=s["c1"], lead_id=s["lead"], history=history, gate="cold", source="system",
                  request_fingerprint="0" * 64)
    values.update(fields)
    return LeadGateRecord(**values)


def test_model_rules_refuse_mixed_rows(recorded):
    s = recorded
    history = LeadStageHistory.objects.filter(lead_id=s["lead"]).order_by("created_at").first()
    cold_reason = reason(s, "cold", "low_equity")
    with pytest.raises(ValidationError):  # another company's reason
        _record(s, history, move_reason=reason(s, "cold", "low_equity", "c2"), move_reason_kind="cold",
                option_key="x", option_label="x").save()
    other_history = LeadStageHistory.objects.filter(lead_id=s["second"]).first()
    with pytest.raises(ValidationError) as caught:
        _record(s, other_history, move_reason=cold_reason, move_reason_kind="cold", option_key="x", option_label="x").save()
    assert caught.value.code == "cross_lead"
    with pytest.raises(ValidationError) as caught:
        _record(s, history, move_reason=cold_reason, move_reason_kind="dead", gate="dead", option_key="x", option_label="x").save()
    assert caught.value.code == "reason_kind_mismatch"
    with pytest.raises(ValidationError) as caught:
        _record(s, history, gate="cancelled", cancellation_category=category(s, "underwriting"),
                cancellation_reason=creason(s, "seller_issues", "other"), category_key="x", category_label="x",
                option_key="x", option_label="x").save()
    assert caught.value.code == "option_wrong_category"


@pytest.mark.parametrize("bad", [
    {"move_reason": None},  # cold without a reason
    {"move_reason_kind": "dead"},  # kind is not the gate
    {"option_key": ""},  # a reason without its snapshot
    {"request_fingerprint": "abc"},
    {"gate": "nope"},
    {"source": "api"},  # api without an actor
])
def test_database_checks_refuse_inconsistent_records(recorded, bad):
    s = recorded
    history = LeadStageHistory.objects.filter(lead_id=s["lead"]).order_by("created_at").first()
    row = _record(s, history, move_reason=reason(s, "cold", "low_equity"), move_reason_kind="cold",
                  option_key="low_equity", option_label="Low equity")
    for name, value in bad.items():
        setattr(row, name, value)
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadGateRecord.objects.bulk_create([row])


def test_one_record_per_history_row_and_per_company_request_id(recorded):
    s = recorded
    record = s["record"]
    history = LeadStageHistory.objects.filter(lead_id=s["lead"]).order_by("created_at").first()
    row = dict(move_reason=reason(s, "cold", "low_equity"), move_reason_kind="cold", option_key="a", option_label="A")
    with pytest.raises(IntegrityError), transaction.atomic():  # the moved-into history row already has one
        LeadGateRecord.objects.bulk_create([_record(s, record.history, **row)])
    request_id = uuid.uuid4()
    LeadGateRecord.objects.bulk_create([_record(s, history, request_id=request_id, **row)])
    second = LeadStageHistory.objects.filter(lead_id=s["second"]).first()
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadGateRecord.objects.bulk_create([_record(s, second, lead_id=s["second"], request_id=request_id, **row)])
    # Without a request id: any number.
    assert LeadGateRecord.objects.filter(request_id__isnull=True).count() == 1
    LeadGateRecord.objects.bulk_create([_record(s, second, lead_id=s["second"], **row)])


# --- idempotency ---------------------------------------------------------------------------------


def test_the_same_submission_replays_without_writing(g):
    s = g
    request_id = str(uuid.uuid4())
    form = _dead_with_note(s)
    first = post(s, "user", s["lead"], dead(s), 1, form, request_id=request_id)
    assert first.status_code == 200 and "Idempotent-Replay" not in first
    after = counts()
    for version in (1, 2, 99):  # expected_version is not part of the submission's identity
        again = post(s, "user", s["lead"], dead(s), version, form, request_id=request_id)
        assert again.status_code == 200, again.json()
        assert again["Idempotent-Replay"] == "true"
        assert again.json()["version"] == 2 and again.json() == first.json()
    assert counts() == after
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    assert str(record.request_id) == request_id


def test_a_replay_shows_the_leads_current_state(g):
    s = g
    request_id = str(uuid.uuid4())
    assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s), request_id=request_id).status_code == 200
    assert post(s, "admin", s["lead"], stage(s, "cold_leads", "nurture"), 2).status_code == 200
    again = post(s, "admin", s["lead"], cold(s), 1, cold_form(s), request_id=request_id)
    assert again.status_code == 200 and again.json()["version"] == 3 and again.json()["stage"]["id"] == str(
        stage(s, "cold_leads", "nurture").pk)


def test_a_reused_request_id_with_anything_different_is_a_conflict(g):
    s = g
    request_id = str(uuid.uuid4())
    assert post(s, "user", s["lead"], cold(s), 1, cold_form(s), request_id=request_id).status_code == 200
    after, state = counts(), lead_state(s["second"])
    for who, lead_id, form in (
        ("user", s["lead"], cold_form(s, "not_ready")),  # another payload
        ("user", s["second"], cold_form(s)),  # another lead
        ("admin", s["lead"], cold_form(s)),  # another actor
    ):
        res = post(s, who, lead_id, cold(s), 1, form, request_id=request_id)
        assert res.status_code == 409, res.json()
        assert res.json() == {"detail": res.json()["detail"], "code": "request_id_conflict"}
    assert counts() == after and lead_state(s["second"]) == state


def test_request_ids_are_scoped_to_the_company(g):
    s = g
    request_id = str(uuid.uuid4())
    assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s), request_id=request_id).status_code == 200
    foreign = {"gate": "cold", "reason": ids(reason(s, "cold", "low_equity", "c2"))}
    res = post(s, "other", s["foreign"], cold(s, "c2"), 1, foreign, company="c2", request_id=request_id)
    assert res.status_code == 200 and "Idempotent-Replay" not in res
    assert LeadGateRecord.objects.filter(request_id=request_id).count() == 2


def test_a_refused_submission_stores_nothing_so_its_id_can_be_used_again(g):
    s = g
    request_id = str(uuid.uuid4())
    form = {"gate": "cancelled", "category": ids(category(s, "underwriting")), "reason": ids(creason(s, "underwriting", "other"))}
    assert post(s, "admin", s["lead"], cancelled(s), 1, form, request_id=request_id).status_code == 400
    res = post(s, "admin", s["lead"], cancelled(s), 1, {**form, "note": "Fixed"}, request_id=request_id)
    assert res.status_code == 200 and "Idempotent-Replay" not in res


def test_the_fingerprint_normalises_ids_and_the_note(g):
    s = g
    request_id = str(uuid.uuid4())
    form = {"gate": "dead", "reason": ids(reason(s, "dead", "spam")), "note": "Gone"}
    assert post(s, "admin", s["lead"], dead(s), 1, form, request_id=request_id).status_code == 200
    variant = {"gate": "dead", "reason": ids(reason(s, "dead", "spam")).upper(), "note": "  Gone \n"}
    again = post(s, "admin", s["lead"], dead(s), 1, variant, request_id=request_id)
    assert again.status_code == 200 and again["Idempotent-Replay"] == "true"
    lead, b, st = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert move_gates.fingerprint(lead, b, st, {"gate": "cold", "reason": None}) != move_gates.fingerprint(
        lead, b, st, {"gate": "cold"})  # a null and an absent key differ
    assert move_gates.fingerprint(lead, b, st, {"gate": "cold"}) != move_gates.fingerprint(lead, b, st, {"gate": "dead"})
    assert move_gates.fingerprint(str(lead).upper(), b, st, {"gate": "cold"}) == move_gates.fingerprint(lead, b, st, {"gate": "cold"})


def test_a_replay_needs_the_lead_to_still_be_visible(g):
    s = g
    request_id = str(uuid.uuid4())
    assert post(s, "user", s["lead"], cold(s), 1, cold_form(s), request_id=request_id).status_code == 200
    LeadSeat.objects.filter(lead_id=s["lead"], membership=s["user"]).delete()
    res = post(s, "user", s["lead"], cold(s), 1, cold_form(s), request_id=request_id)
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


class _MissOnce:
    """Make the first replay lookup miss, as if the advisory lock had been bypassed."""

    def __init__(self):
        self.calls = 0

    def filter(self, **kwargs):
        self.calls += 1
        rows = LeadGateRecord._default_manager.filter(**kwargs)
        return rows.none() if self.calls == 1 else rows


def _race(monkeypatch, s, request_id):
    first = _service(s, "user", s["lead"], cold(s), 1, cold_form(s), request_id=request_id)
    assert first.changed
    shim = _MissOnce()
    monkeypatch.setattr(editing, "LeadGateRecord", type("Shim", (), {"objects": shim}))
    return shim


@pytest.mark.django_db(transaction=True)
def test_a_unique_race_is_run_again_once_and_resolves(g, monkeypatch):
    """The second submission reaches the insert, hits the unique index, is rolled back and re-run: a conflict."""
    s = g
    request_id = uuid.uuid4()
    shim = _race(monkeypatch, s, request_id)
    state = lead_state(s["second"])
    with pytest.raises(AccessValidationError) as caught:
        _service(s, "user", s["second"], cold(s), 1, cold_form(s), request_id=request_id)
    assert caught.value.code == "request_id_conflict" and shim.calls == 2
    assert lead_state(s["second"]) == state and LeadGateRecord.objects.filter(request_id=request_id).count() == 1


def test_inside_a_callers_transaction_the_race_is_not_re_run(g, monkeypatch):
    s = g
    request_id = uuid.uuid4()
    shim = _race(monkeypatch, s, request_id)
    state = lead_state(s["second"])
    with pytest.raises(IntegrityError):
        _service(s, "user", s["second"], cold(s), 1, cold_form(s), request_id=request_id)
    assert shim.calls == 1 and lead_state(s["second"]) == state


def test_a_request_id_needs_a_form_in_the_service_too(g):
    s = g
    with pytest.raises(AccessValidationError) as caught:
        _service(s, "admin", s["lead"], stage(s, "active_leads", "discovery"), 1, None, request_id=uuid.uuid4())
    assert caught.value.code == "invalid_request"


# --- cost and schema -----------------------------------------------------------------------------


# Whole requests (authentication, tenant, the move, the LeadDetail response), measured on SQLite. The
# gated path adds the company re-read, the replay lookup, the option reads, the record and (cancelled
# with a note) the note and its event to the plain move's 22. Flat: no per-row cost.
# PostgreSQL runs one more query per submission: the request id's advisory lock (``move_gates.lock_request``).
# D2.2c-3 H1: +1 each, the response's LeadDetail prefetches the open Deal for current_deal (one query).
# D2.2c-3 H3: cancelled +1, the move reads the lead's open Deal to cancel it (measured on SQLite: 35 -> 36).
QUERY_CAP = {"sqlite": {"cold": 30, "cancelled": 36}, "postgresql": {"cold": 31, "cancelled": 37}}


def test_query_counts(g, django_assert_max_num_queries):
    s = g
    cap = QUERY_CAP["postgresql" if connection.vendor == "postgresql" else "sqlite"]
    with django_assert_max_num_queries(cap["cold"]):
        assert post(s, "admin", s["lead"], cold(s), 1, cold_form(s), request_id=str(uuid.uuid4())).status_code == 200
    form = {"gate": "cancelled", "category": ids(category(s, "underwriting")), "reason": ids(creason(s, "underwriting", "other")),
            "note": "n"}
    with django_assert_max_num_queries(cap["cancelled"]):
        assert post(s, "admin", s["second"], cancelled(s), 1, form, request_id=str(uuid.uuid4())).status_code == 200



def test_the_schema_documents_the_form_and_the_replay_header():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    move = schema["paths"]["/api/v1/companies/{company_id}/leads/{lead_id}/move/"]["post"]
    components = schema["components"]["schemas"]
    assert {"form", "request_id"} <= set(components["LeadMove"]["properties"])
    assert set(components["MoveFormSubmission"]["properties"]) == {
        "gate", "reason", "category", "note",
        # D2.2c-3 H3: the Under Contract hand-off.
        "deal_type", "contract_price", "listed_at", "projected_fee", "scheduled_closing_date", "contract_sent_on",
        "listing_agreement_sent_on", "dispo", "tc",
    }
    assert "Idempotent-Replay" in move["responses"]["200"]["headers"]
    assert {"400", "403", "404", "409"} <= set(move["responses"])
