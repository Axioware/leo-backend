"""
Stage D2.2c-3 H3: the Under Contract hand-off (a Sales lead moved into the Under Contract board with its
form) and the Cancelled move's Deal cancellation.

Success for every deal type and the Retail Listing variant; every field rule (required, optional, amounts,
dates, the other variant's fields, deal-type options, holders); the seat rules (kept, filled,
``seat_already_held``); the Deal rules (``deal_already_open``, ``recontract_not_supported``); the origin
rule (Sales only); permissions; idempotency and versions; rollback at every write; the Cancelled move;
unchanged Cold / Dead and ordinary seat endpoints; query counts; the move-forms definition and OpenAPI.
Concurrency is PostgreSQL-only (``pg/test_pg_handoff.py``).
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.access.models import MembershipPermission
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role, ensure_default_job_roles
from apps.deal_settings import deal_types as dt
from apps.deal_settings.defaults import DEAL_TYPES, ensure_default_deal_types, ensure_default_move_options
from apps.deal_settings.models import CancellationCategory, DealType, MoveReason
from apps.deals.models import Deal
from apps.leads import editing
from apps.leads.models import Lead, LeadEvent, LeadGateRecord, LeadNote, LeadSeat, LeadStageHistory
from apps.pipelines.models import Stage

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db

CONTRACT_KEYS = [key for key, _ in DEAL_TYPES if key not in dt.LISTING_KEYS]


# --- fixtures and helpers ------------------------------------------------------------------------


def give(member, *slugs):
    for slug in slugs:
        assign_job_role(member, JobRole.objects.get(company=member.company, slug=slug))
    return member


@pytest.fixture
def h(crm):
    s = crm
    for key in ("c1", "c2"):
        ensure_default_move_options(s[key])
        ensure_default_deal_types(s[key])
        ensure_default_job_roles(s[key])
    m = s["member"]
    s["dispo"] = give(m(s["c1"], "dispo@example.com", "user"), "operations")
    s["dispo2"] = give(m(s["c1"], "dispo2@example.com", "user"), "operations")
    s["coord"] = give(m(s["c1"], "coord@example.com", "user"), "tc")
    s["coord2"] = give(m(s["c1"], "coord2@example.com", "user"), "tc")
    s["ro_both"] = give(m(s["c1"], "ro-both@example.com", "read_only"), "operations", "tc")
    s["foreign_both"] = give(m(s["c2"], "foreign@example.com", "user"), "operations", "tc")
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()["id"]
    return s


def stage(s, board, key, company="c1"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board, key=key)


def uc(s, key="under_contract"):
    return stage(s, "under_contract", key)


def move_url(s, lead_id):
    return reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})


def post(s, who, target, version, form=None, lead=None, **extra):
    body = {"expected_version": version, "board": str(target.board_id), "stage": str(target.pk), **extra}
    if form is not None:
        body["form"] = form
    return api(s, who).post(move_url(s, lead or s["lead"]), body, format="json")


def dtype(s, key, company="c1"):
    return DealType.objects.get(company=s[company], key=key)


def form(s, key="cash", **changes):
    """A complete valid hand-off form for ``key``; ``changes`` adds, replaces or (None-valued `_drop`) removes."""
    base = {"gate": "under_contract", "deal_type": str(dtype(s, key).pk), "projected_fee": "12000.50",
            "tc": str(s["coord"].pk), "dispo": str(s["dispo"].pk)}
    if key in dt.LISTING_KEYS:
        base["listed_at"] = "320000"
    else:
        base["contract_price"] = "150000"
    drop = changes.pop("drop", ())
    base.update(changes)
    for name in drop:
        base.pop(name, None)
    return base


def fields(res):
    assert res.status_code == 400, res.json()
    assert res.json()["code"] == "move_form_invalid", res.json()
    return {name: [e["code"] for e in errors] for name, errors in res.json()["fields"].items()}


def counts():
    return (
        Deal.objects.count(), LeadSeat.objects.count(), LeadNote.objects.count(), LeadStageHistory.objects.count(),
        LeadGateRecord.objects.count(), LeadEvent.objects.count(),
    )


def lead_state(lead_id):
    row = Lead.objects.get(pk=lead_id)
    return row.version, row.board_id, row.stage_id, row.stage_entered_at


def seats_of(lead_id):
    return dict(LeadSeat.objects.filter(lead_id=lead_id).values_list("role", "membership_id"))


def unchanged(s, before_counts, before_lead):
    assert counts() == before_counts
    assert lead_state(s["lead"]) == before_lead


def seat(s, role, member, lead=None):
    LeadSeat.objects.create(company=s["c1"], lead_id=lead or s["lead"], role=role, membership=member)


def handed_off(s, key="cash", **changes):
    res = post(s, "admin", uc(s), Lead.objects.get(pk=s["lead"]).version, form(s, key, **changes))
    assert res.status_code == 200, res.json()
    return res


# --- success -------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", CONTRACT_KEYS)
def test_a_handoff_with_every_contract_type(h, key):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, key, scheduled_closing_date="2027-02-01", contract_sent_on="2026-12-20"),
               request_id=str(uuid.uuid4()))
    assert res.status_code == 200, res.json()
    body = res.json()
    target = uc(s)
    assert (body["board"]["id"], body["stage"]["id"], body["version"]) == (str(target.board_id), str(target.pk), 2)
    deal = Deal.objects.get(lead_id=s["lead"])
    assert (deal.status, deal.deal_type_key, deal.deal_type_id, deal.opened_by_id, deal.version) == (
        "open", key, dtype(s, key).pk, s["admin"].pk, 1)
    assert (deal.contract_price, deal.projected_fee) == (Decimal("150000.00"), Decimal("12000.50"))
    assert (deal.scheduled_closing_date, deal.contract_sent_on) == (date(2027, 2, 1), date(2026, 12, 20))
    assert deal.listed_at is None and deal.listing_agreement_sent_on is None
    assert seats_of(s["lead"]) == {"sales": s["user"].pk, "operations": s["dispo"].pk, "tc": s["coord"].pk}
    record = LeadGateRecord.objects.get(lead_id=s["lead"])
    history = LeadStageHistory.objects.filter(lead_id=s["lead"]).order_by("-created_at").first()
    assert (record.gate, record.deal_id, record.history_id) == ("under_contract", deal.pk, history.pk)
    assert (history.from_stage.key, history.to_stage_id) == ("new_leads", target.pk)
    assert record.option_key == "" and record.category_key == "" and record.note_id is None
    events = list(LeadEvent.objects.filter(lead_id=s["lead"]).order_by("created_at", "id"))
    events = events[[e.kind for e in events].index("stage_changed"):]  # the hand-off's (creation logged its own)
    assert [e.kind for e in events] == ["stage_changed", "seat_assigned", "seat_assigned"]
    assert events[0].data["gate_record"] == str(record.pk) and events[0].data["deal"] == str(deal.pk)
    assert sorted((e.data["role"], e.data["membership"], e.data["previous"]) for e in events[1:]) == [
        ("operations", str(s["dispo"].pk), None), ("tc", str(s["coord"].pk), None)]
    assert all(e.actor_id == s["admin"].pk for e in events)
    assert body["current_deal"]["id"] == str(deal.pk) and body["current_deal"]["deal_type"]["key"] == key
    assert {(x["role"], x["membership_id"]) for x in body["seats"]} >= {("operations", str(s["dispo"].pk)),
                                                                        ("tc", str(s["coord"].pk))}


def test_a_retail_listing_handoff_uses_the_listing_fields_and_dispo_is_optional(h):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, "retail_listing", drop=["dispo"], listing_agreement_sent_on="2026-12-02"))
    assert res.status_code == 200, res.json()
    deal = Deal.objects.get(lead_id=s["lead"])
    assert (deal.listed_at, deal.listing_agreement_sent_on, deal.projected_fee) == (
        Decimal("320000.00"), date(2026, 12, 2), Decimal("12000.50"))
    assert deal.contract_price is None and deal.contract_sent_on is None
    assert seats_of(s["lead"]) == {"sales": s["user"].pk, "tc": s["coord"].pk}  # no Dispo: none was required
    assert LeadEvent.objects.filter(lead_id=s["lead"], kind="seat_assigned").exclude(data__role="sales").count() == 1


def test_a_retail_listing_handoff_may_name_a_dispo(h):
    s = h
    handed_off(s, "retail_listing")
    assert seats_of(s["lead"])["operations"] == s["dispo"].pk


def test_optional_fields_may_be_omitted_and_the_note_is_stored(h):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, "novation", note="  Signed today  "))
    assert res.status_code == 200, res.json()
    deal = Deal.objects.get(lead_id=s["lead"])
    assert deal.scheduled_closing_date is None and deal.contract_sent_on is None
    note = LeadNote.objects.get(lead_id=s["lead"])
    assert note.body == "Signed today" and note.author_id == s["admin"].pk
    assert LeadGateRecord.objects.get(lead_id=s["lead"]).note_id == note.pk
    kinds = list(LeadEvent.objects.filter(lead_id=s["lead"]).order_by("created_at", "id").values_list("kind", flat=True))
    assert kinds[-1] == "note_added"


@pytest.mark.parametrize("value,stored", [(0, Decimal("0")), ("0.00", Decimal("0")), (150000.5, Decimal("150000.50")),
                                          ("999999999999.99", Decimal("999999999999.99"))])
def test_amounts_accept_numbers_and_decimal_strings(h, value, stored):
    s = h
    handed_off(s, contract_price=value, projected_fee=value)
    deal = Deal.objects.get(lead_id=s["lead"])
    assert deal.contract_price == stored and deal.projected_fee == stored


def test_a_user_with_leads_edit_may_hand_off(h):
    s = h
    res = post(s, "user", uc(s), 1, form(s))
    assert res.status_code == 200, res.json()
    assert Deal.objects.get(lead_id=s["lead"]).opened_by_id == s["user"].pk


def test_a_handoff_from_any_sales_board_invokes_the_gate(h):
    s = h
    origin = stage(s, "on_market", Stage.objects.filter(company=s["c1"], board__key="on_market").first().key)
    Lead.objects.filter(pk=s["lead"]).update(board_id=origin.board_id, stage_id=origin.pk)
    res = post(s, "admin", uc(s), 1)
    assert res.status_code == 409 and res.json()["code"] == "move_form_required"
    assert res.json()["gate"]["key"] == "under_contract"
    handed_off(s)
    assert Deal.objects.filter(lead_id=s["lead"], status="open").count() == 1


def test_the_lead_may_land_on_any_stage_of_the_under_contract_board(h):
    s = h
    res = post(s, "admin", uc(s, "in_escrow"), 1, form(s))
    assert res.status_code == 200, res.json()
    assert Lead.objects.get(pk=s["lead"]).stage.key == "in_escrow"


# --- origin: Operations moves stay ordinary -------------------------------------------------------


def test_an_operations_origin_move_into_under_contract_is_ordinary(h):
    s = h
    origin = stage(s, "canceled_and_stuck", "stuck")
    Lead.objects.filter(pk=s["lead"]).update(board_id=origin.board_id, stage_id=origin.pk)
    before = Deal.objects.count(), LeadGateRecord.objects.count()
    res = post(s, "admin", uc(s), 1, form(s))  # a form for a move that needs none
    assert res.status_code == 409 and res.json()["code"] == "gate_mismatch" and res.json()["gate"] is None
    res = post(s, "admin", uc(s), 1)
    assert res.status_code == 200, res.json()
    assert Lead.objects.get(pk=s["lead"]).stage_id == uc(s).pk
    assert (Deal.objects.count(), LeadGateRecord.objects.count()) == before
    assert seats_of(s["lead"]) == {"sales": s["user"].pk}


def test_moves_inside_operations_boards_are_unchanged(h):
    s = h
    handed_off(s)
    for i, target in enumerate((uc(s, "in_escrow"), stage(s, "canceled_and_stuck", "stuck"), uc(s, "under_contract"),
                                stage(s, "closed", "closed")), start=2):
        res = post(s, "admin", target, i)
        assert res.status_code == 200, (target.key, res.json())
    assert Deal.objects.filter(lead_id=s["lead"]).count() == 1  # only the hand-off opened one


# --- validation ------------------------------------------------------------------------------------


def test_all_required_fields_are_reported_together(h):
    s = h
    res = post(s, "admin", uc(s), 1, {"gate": "under_contract"})
    assert fields(res) == {"deal_type": ["required"], "projected_fee": ["required"], "tc": ["required"]}
    res = post(s, "admin", uc(s), 1, {"gate": "under_contract", "deal_type": str(dtype(s, "cash").pk)})
    assert fields(res) == {"contract_price": ["required"], "projected_fee": ["required"], "tc": ["required"],
                           "dispo": ["required"]}
    res = post(s, "admin", uc(s), 1, {"gate": "under_contract", "deal_type": str(dtype(s, "retail_listing").pk)})
    assert fields(res) == {"listed_at": ["required"], "projected_fee": ["required"], "tc": ["required"]}


@pytest.mark.parametrize("name", ["contract_price", "projected_fee"])
@pytest.mark.parametrize("value", [-1, "-0.01", "abc", "1.234", True, "1e15", [1], {"a": 1}, "1234567890123.00"])
def test_invalid_amounts(h, name, value):
    assert fields(post(h, "admin", uc(h), 1, form(h, **{name: value}))) == {name: ["invalid"]}


@pytest.mark.parametrize("name", ["scheduled_closing_date", "contract_sent_on"])
@pytest.mark.parametrize("value", ["2026-13-01", "01/02/2026", "2026-02-30", 20260101, "2026-02-01T10:00:00", True])
def test_invalid_dates(h, name, value):
    assert fields(post(h, "admin", uc(h), 1, form(h, **{name: value}))) == {name: ["invalid"]}


def test_the_listing_variant_refuses_the_contract_fields(h):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, "retail_listing", contract_price="1", contract_sent_on="2026-12-01"))
    assert fields(res) == {"contract_price": ["not_allowed"], "contract_sent_on": ["not_allowed"]}


def test_the_contract_variant_refuses_the_listing_fields(h):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, "cash", listed_at="1", listing_agreement_sent_on="2026-12-01"))
    assert fields(res) == {"listed_at": ["not_allowed"], "listing_agreement_sent_on": ["not_allowed"]}


def test_the_other_variants_fields_sent_empty_count_as_not_sent(h):
    s = h
    handed_off(s, "cash", listed_at=None, listing_agreement_sent_on="")
    assert Deal.objects.get(lead_id=s["lead"]).listed_at is None


def test_the_variant_follows_the_stable_key_not_the_label(h):
    s = h
    DealType.objects.filter(company=s["c1"], key="retail_listing").update(label="Cash")
    DealType.objects.filter(company=s["c1"], key="cash").update(label="Retail Listing")
    handed_off(s, "retail_listing", drop=["dispo"])
    assert Deal.objects.get(lead_id=s["lead"]).listed_at == Decimal("320000.00")


def test_deal_type_option_rules(h):
    s = h
    DealType.objects.filter(company=s["c1"], key="jv").update(is_enabled=False)
    custom = DealType.objects.create(company=s["c1"], key="subject_to", label="Subject To", position=20)
    custom.removed_at = timezone.now()
    custom.save()
    cases = {
        str(dtype(s, "jv").pk): "option_disabled",
        str(custom.pk): "option_not_found",
        str(dtype(s, "cash", "c2").pk): "option_not_found",  # another company's
        str(uuid.uuid4()): "option_not_found",
        "not-a-uuid": "invalid",
        7: "invalid",
    }
    for value, code in cases.items():
        res = post(s, "admin", uc(s), 1, form(s, deal_type=value, drop=["contract_price", "dispo"]))
        assert fields(res) == {"deal_type": [code]}, value


def test_a_custom_enabled_deal_type_uses_the_contract_variant(h):
    s = h
    custom = DealType.objects.create(company=s["c1"], key="subject_to", label="Subject To", position=20)
    handed_off(s, deal_type=str(custom.pk))
    assert Deal.objects.get(lead_id=s["lead"]).deal_type_key == "subject_to"


def test_holder_rules_are_reported_on_dispo_and_tc(h):
    s = h
    removed = give(s["member"](s["c1"], "removed@example.com", "user"), "operations", "tc")
    CompanyMembership.objects.filter(pk=removed.pk).update(status="removed")
    cases = [
        ({"dispo": str(s["coord"].pk), "tc": str(s["dispo"].pk)},
         {"dispo": ["seat_holder_ineligible"], "tc": ["seat_holder_ineligible"]}),  # each lacks the other's role
        ({"dispo": str(s["ro_both"].pk), "tc": str(s["ro_both"].pk)},
         {"dispo": ["seat_holder_read_only"], "tc": ["seat_holder_read_only"]}),
        ({"dispo": str(s["foreign_both"].pk), "tc": str(s["foreign_both"].pk)},
         {"dispo": ["seat_holder_not_found"], "tc": ["seat_holder_not_found"]}),  # another company's member
        ({"dispo": str(removed.pk), "tc": str(uuid.uuid4())},
         {"dispo": ["seat_holder_not_found"], "tc": ["seat_holder_not_found"]}),
        ({"dispo": "x", "tc": 5}, {"dispo": ["invalid"], "tc": ["invalid"]}),
        ({"dispo": str(s["admin"].pk), "tc": str(s["coord"].pk)}, {"dispo": ["seat_holder_ineligible"]}),
    ]
    for changes, expected in cases:
        assert fields(post(s, "admin", uc(s), 1, form(s, **changes))) == expected, changes


def test_an_inactive_account_and_an_inactive_job_role_are_refused(h):
    s = h
    from django.contrib.auth import get_user_model

    get_user_model().objects.filter(pk=s["dispo"].user_id).update(is_active=False)
    JobRole.objects.filter(company=s["c1"], slug="tc").update(is_active=False)
    assert fields(post(s, "admin", uc(s), 1, form(s))) == {"dispo": ["seat_holder_not_found"],
                                                           "tc": ["seat_holder_ineligible"]}


def test_unknown_fields_and_a_wrong_claim_are_refused(h):
    s = h
    res = post(s, "admin", uc(s), 1, form(s, campaign="x"))
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"
    res = post(s, "admin", uc(s), 1, {**form(s), "gate": "cold"})
    assert res.status_code == 409 and res.json()["code"] == "gate_mismatch"
    assert res.json()["gate"]["key"] == "under_contract"


def test_every_refusal_writes_nothing(h):
    s = h
    before = counts(), lead_state(s["lead"])
    for bad in ({"gate": "under_contract"}, form(s, contract_price="-1"), form(s, tc=str(s["dispo"].pk))):
        assert post(s, "admin", uc(s), 1, bad).status_code == 400
    unchanged(s, *before)


# --- seats ------------------------------------------------------------------------------------------


def test_a_seat_already_held_by_the_chosen_member_is_kept(h):
    s = h
    seat(s, "operations", s["dispo"])
    kept = LeadSeat.objects.get(lead_id=s["lead"], role="operations")
    handed_off(s)
    again = LeadSeat.objects.get(lead_id=s["lead"], role="operations")
    assert (again.pk, again.assigned_at) == (kept.pk, kept.assigned_at)
    events = LeadEvent.objects.filter(lead_id=s["lead"], kind="seat_assigned").exclude(data__role="sales")
    assert [e.data["role"] for e in events] == ["tc"]  # only the empty seat was filled


def test_an_omitted_optional_dispo_keeps_the_current_holder(h):
    s = h
    seat(s, "operations", s["dispo2"])
    handed_off(s, "retail_listing", drop=["dispo"])
    assert seats_of(s["lead"])["operations"] == s["dispo2"].pk


def test_an_omitted_optional_dispo_keeps_even_a_holder_who_is_no_longer_eligible(h):
    s = h
    seat(s, "operations", s["user2"])  # an Admin put a member without the Operations role there
    handed_off(s, "retail_listing", drop=["dispo"])
    assert seats_of(s["lead"])["operations"] == s["user2"].pk


@pytest.mark.parametrize("held", [["operations"], ["tc"], ["operations", "tc"]])
def test_a_different_holder_is_seat_already_held(h, held):
    s = h
    others = {"operations": s["dispo2"], "tc": s["coord2"]}
    for role in held:
        seat(s, role, others[role])
    before = counts(), lead_state(s["lead"])
    res = post(s, "admin", uc(s), 1, form(s))
    assert res.status_code == 409, res.json()
    names = {"operations": "dispo", "tc": "tc"}
    assert res.json() == {"detail": "A chosen seat already has a different holder.", "code": "seat_already_held",
                          "fields": {names[r]: [{"code": "seat_already_held"}] for r in sorted(held)}}
    unchanged(s, *before)


def test_a_required_tc_must_be_sent_even_when_the_seat_is_held(h):
    s = h
    seat(s, "tc", s["coord"])
    assert fields(post(s, "admin", uc(s), 1, form(s, drop=["tc"]))) == {"tc": ["required"]}


def test_form_errors_come_before_state_refusals(h):
    s = h
    seat(s, "tc", s["coord2"])
    Deal.objects.create(lead_id=s["lead"], deal_type=dtype(s, "cash"))
    assert fields(post(s, "admin", uc(s), 1, form(s, projected_fee="x"))) == {"projected_fee": ["invalid"]}


# --- deals ------------------------------------------------------------------------------------------


def test_a_lead_with_an_open_deal_cannot_be_handed_off_again(h):
    s = h
    Deal.objects.create(lead_id=s["lead"], deal_type=dtype(s, "cash"))
    before = counts(), lead_state(s["lead"])
    res = post(s, "admin", uc(s), 1, form(s))
    assert res.status_code == 409 and res.json()["code"] == "deal_already_open", res.json()
    unchanged(s, *before)


@pytest.mark.parametrize("status,stamp", [("cancelled", "cancelled_at"), ("closed", "closed_at")])
def test_a_lead_with_a_historical_deal_cannot_be_re_contracted(h, status, stamp):
    s = h
    old = Deal.objects.create(lead_id=s["lead"], deal_type=dtype(s, "cash"))
    Deal.objects.filter(pk=old.pk).update(status=status, **{stamp: timezone.now()})
    before = counts(), lead_state(s["lead"])
    res = post(s, "admin", uc(s), 1, form(s))
    assert res.status_code == 409 and res.json()["code"] == "recontract_not_supported", res.json()
    unchanged(s, *before)
    assert Deal.objects.get(pk=old.pk).status == status


def test_a_second_handoff_after_returning_to_sales_is_refused(h):
    s = h
    handed_off(s)
    back = stage(s, "active_leads", "discovery")
    Lead.objects.filter(pk=s["lead"]).update(board_id=back.board_id, stage_id=back.pk)  # e.g. moved back by an Admin
    res = post(s, "admin", uc(s), 2, form(s))
    assert res.status_code == 409 and res.json()["code"] == "deal_already_open"
    assert Deal.objects.filter(lead_id=s["lead"]).count() == 1


# --- permissions -----------------------------------------------------------------------------------


def test_a_read_only_actor_is_refused(h):
    s = h
    res = post(s, "ro", uc(s), 1, form(s))
    assert res.status_code == 403, res.json()  # the endpoint's leads.edit check refuses it first (no service call)
    assert not Deal.objects.exists()


def test_an_actor_whose_leads_edit_is_denied_is_refused(h):
    s = h
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    res = post(s, "user", uc(s), 1, form(s))
    assert res.status_code == 403, res.json()  # the endpoint's leads.edit check refuses it first (no service call)
    assert not Deal.objects.exists() and seats_of(s["lead"]) == {"sales": s["user"].pk}


def test_the_handoff_asks_the_seat_policy_for_each_seat_in_the_handoff_context(h, monkeypatch):
    """The seat policy (``seats.authorize`` in the HANDOFF context) is consulted per seat, and its
    refusal refuses the hand-off with nothing written: the hand-off is not a general seat permission."""
    from apps.access.exceptions import AccessDenied
    from apps.leads import seats

    s = h
    asked = []
    real = seats.authorize

    def spy(actor_membership, effective, *, role, context, lead=None):
        asked.append((role, context))
        return real(actor_membership, effective, role=role, context=context, lead=lead)

    monkeypatch.setattr(seats, "authorize", spy)
    handed_off(s)
    assert sorted(asked) == [("operations", seats.HANDOFF), ("tc", seats.HANDOFF)]

    def refuse(actor_membership, effective, *, role, context, lead=None):
        raise AccessDenied("not_authorized", "You cannot hand this lead off.")

    s["lead"] = post_lead(s, "admin", first_name="Sam", assign_to=str(s["user"].pk)).json()["id"]
    monkeypatch.setattr(seats, "authorize", refuse)  # after creating the lead: creation asks the policy too
    before = counts()
    res = post(s, "admin", uc(s), 1, form(s))
    assert res.status_code == 403 and res.json()["code"] == "not_authorized", res.json()
    assert counts() == before


def test_another_companys_lead_is_not_found(h):
    s = h
    foreign = post_lead(s, "other", "c2", first_name="F", assign_to=str(s["other"].pk)).json()["id"]
    res = post(s, "admin", uc(s), 1, form(s), lead=foreign)
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


def test_the_ordinary_seat_endpoints_stay_admin_only(h):
    s = h
    url = reverse("lead-seat", kwargs={"company_id": s["c1"].pk, "lead_id": s["lead"], "role": "operations"})
    res = api(s, "user").put(url, {"expected_version": 1, "membership": str(s["dispo"].pk)}, format="json")
    assert res.status_code == 403 and res.json()["detail"] == "Only an Admin can change a lead's seats."
    handed_off(s)
    res = api(s, "user").delete(f"{url}?expected_version=2")
    assert res.status_code == 403 and seats_of(s["lead"])["operations"] == s["dispo"].pk


# --- idempotency and versions ----------------------------------------------------------------------


def test_a_replay_writes_nothing_more(h):
    s = h
    request_id = str(uuid.uuid4())
    first = post(s, "admin", uc(s), 1, form(s), request_id=request_id)
    assert first.status_code == 200 and "Idempotent-Replay" not in first
    after = counts()
    again = post(s, "admin", uc(s), 1, form(s), request_id=request_id)
    assert again.status_code == 200 and again["Idempotent-Replay"] == "true"
    assert counts() == after and again.json()["version"] == 2
    assert again.json()["current_deal"]["id"] == first.json()["current_deal"]["id"]


def test_the_same_request_id_with_another_form_conflicts(h):
    s = h
    request_id = str(uuid.uuid4())
    assert post(s, "admin", uc(s), 1, form(s), request_id=request_id).status_code == 200
    after = counts()
    res = post(s, "admin", uc(s), 1, form(s, projected_fee="1"), request_id=request_id)
    assert res.status_code == 409 and res.json()["code"] == "request_id_conflict"
    assert counts() == after


def test_a_stale_version_is_a_conflict_and_writes_nothing(h):
    s = h
    before = counts(), lead_state(s["lead"])
    res = post(s, "admin", uc(s), 7, form(s))
    assert res.status_code == 409 and res.json()["code"] == "version_conflict" and res.json()["current_version"] == 1
    unchanged(s, *before)


def test_a_duplicate_handoff_with_the_old_version_is_a_conflict(h):
    s = h
    handed_off(s)
    res = post(s, "admin", uc(s), 1, form(s))  # another submission, no request id, the version before the first
    assert res.status_code == 409 and res.json()["code"] == "version_conflict"
    assert Deal.objects.filter(lead_id=s["lead"]).count() == 1


# --- rollback ---------------------------------------------------------------------------------------


def _boom(*args, **kwargs):
    raise RuntimeError("boom")


WRITE_STAGES = ["deal", "seat", "note", "history", "record", "lead", "stage_event", "seat_event", "note_event"]


@pytest.mark.parametrize("stage_name", WRITE_STAGES)
def test_a_failure_at_any_write_rolls_the_whole_handoff_back(h, monkeypatch, stage_name):
    s = h
    seat(s, "operations", s["dispo"])  # a kept seat must survive untouched too
    before = counts(), lead_state(s["lead"]), seats_of(s["lead"])
    real_event = editing._event
    targets = {"deal": (Deal, "save"), "seat": (LeadSeat, "save"), "note": (LeadNote, "save"),
               "history": (LeadStageHistory, "save"), "record": (LeadGateRecord, "save"), "lead": (editing, "_save")}
    if stage_name in targets:
        monkeypatch.setattr(*targets[stage_name], _boom)
    else:
        kind = {"stage_event": "stage_changed", "seat_event": "seat_assigned", "note_event": "note_added"}[stage_name]
        monkeypatch.setattr(editing, "_event",
                            lambda lead, actor, k, **d: _boom() if k == kind else real_event(lead, actor, k, **d))
    client = api(s, "admin")
    client.raise_request_exception = False
    res = client.post(move_url(s, s["lead"]), {"expected_version": 1, "board": str(uc(s).board_id),
                                               "stage": str(uc(s).pk), "request_id": str(uuid.uuid4()),
                                               "form": form(s, note="n")}, format="json")
    assert res.status_code == 500
    assert (counts(), lead_state(s["lead"]), seats_of(s["lead"])) == before
    assert not Deal.objects.exists() and not LeadGateRecord.objects.exists()


# --- Cancelled --------------------------------------------------------------------------------------


def cancelled_form(s):
    return {"gate": "cancelled", "category": str(CancellationCategory.objects.get(company=s["c1"], key="title_issues").pk)}


def test_a_cancelled_move_cancels_the_open_deal_and_keeps_the_seats(h):
    s = h
    handed_off(s)
    deal = Deal.objects.get(lead_id=s["lead"])
    before_seats = seats_of(s["lead"])
    target = stage(s, "canceled_and_stuck", "cancelled")
    res = post(s, "admin", target, 2, cancelled_form(s))
    assert res.status_code == 200, res.json()
    deal.refresh_from_db()
    assert (deal.status, deal.version) == ("cancelled", 2) and deal.cancelled_at is not None
    assert deal.closed_at is None and deal.contract_price == Decimal("150000.00")  # the record is kept as it was
    assert seats_of(s["lead"]) == before_seats
    # D2.3b-1 [LEO]: the cancelled Deal stays the lead's current Deal (it was hidden before).
    current = res.json()["current_deal"]
    assert (current["id"], current["status"]) == (str(deal.pk), "cancelled") and current["cancelled_at"]
    event = LeadEvent.objects.filter(lead_id=s["lead"], kind="stage_changed").order_by("-created_at").first()
    assert event.data["cancelled_deal"] == str(deal.pk)
    record = LeadGateRecord.objects.get(gate="cancelled", lead_id=s["lead"])
    assert record.deal_id is None and event.data["gate_record"] == str(record.pk)
    assert Deal.objects.filter(lead_id=s["lead"]).count() == 1
    assert LeadGateRecord.objects.get(gate="under_contract").deal_id == deal.pk  # the hand-off record is untouched


def test_a_cancelled_move_without_a_deal_changes_no_deal(h):
    s = h
    res = post(s, "admin", stage(s, "canceled_and_stuck", "cancelled"), 1, cancelled_form(s))
    assert res.status_code == 200, res.json()
    event = LeadEvent.objects.filter(lead_id=s["lead"], kind="stage_changed").order_by("-created_at").first()
    assert "cancelled_deal" not in event.data and not Deal.objects.exists()


def test_a_cancelled_move_leaves_historical_deals_alone(h):
    s = h
    old = Deal.objects.create(lead_id=s["lead"], deal_type=dtype(s, "cash"))
    stamp = timezone.now()
    Deal.objects.filter(pk=old.pk).update(status="closed", closed_at=stamp)
    assert post(s, "admin", stage(s, "canceled_and_stuck", "cancelled"), 1, cancelled_form(s)).status_code == 200
    old.refresh_from_db()
    assert (old.status, old.closed_at, old.cancelled_at, old.version) == ("closed", stamp, None, 1)


@pytest.mark.parametrize("patch", ["deal", "history", "lead", "stage_event"])
def test_a_failed_cancellation_rolls_the_whole_move_back(h, monkeypatch, patch):
    s = h
    handed_off(s)
    deal = Deal.objects.get(lead_id=s["lead"])
    before = counts(), lead_state(s["lead"]), seats_of(s["lead"])
    real_event = editing._event
    if patch == "deal":
        monkeypatch.setattr(Deal, "save", _boom)
    elif patch == "history":
        monkeypatch.setattr(LeadStageHistory, "save", _boom)
    elif patch == "lead":
        monkeypatch.setattr(editing, "_save", _boom)
    else:
        monkeypatch.setattr(editing, "_event",
                            lambda lead, actor, k, **d: _boom() if k == "stage_changed" else real_event(lead, actor, k, **d))
    client = api(s, "admin")
    client.raise_request_exception = False
    target = stage(s, "canceled_and_stuck", "cancelled")
    res = client.post(move_url(s, s["lead"]), {"expected_version": 2, "board": str(target.board_id),
                                               "stage": str(target.pk), "form": cancelled_form(s)}, format="json")
    assert res.status_code == 500
    assert (counts(), lead_state(s["lead"]), seats_of(s["lead"])) == before
    deal.refresh_from_db()
    assert (deal.status, deal.cancelled_at, deal.version) == ("open", None, 1)


# --- other workflows unchanged ------------------------------------------------------------------------


def test_cold_and_dead_moves_leave_the_deal_and_seats_alone(h):
    s = h
    handed_off(s)
    deal = Deal.objects.get(lead_id=s["lead"])
    held = seats_of(s["lead"])
    cold = {"gate": "cold", "reason": str(MoveReason.objects.get(company=s["c1"], kind="cold", key="low_equity").pk)}
    assert post(s, "admin", stage(s, "cold_leads", "unresponsive"), 2, cold).status_code == 200
    dead = {"gate": "dead", "reason": str(MoveReason.objects.get(company=s["c1"], kind="dead", key="spam").pk)}
    assert post(s, "admin", stage(s, "dead_leads", "dead"), 3, dead).status_code == 200
    deal.refresh_from_db()
    assert (deal.status, deal.version) == ("open", 1) and seats_of(s["lead"]) == held


# --- query counts -----------------------------------------------------------------------------------

# Measured: 48 queries on SQLite, 51 on PostgreSQL, for a hand-off filling both seats with a note.
# PostgreSQL issues three queries SQLite does not: the request-id advisory transaction lock
# (SELECT pg_advisory_xact_lock), and a FOR SHARE lock on each chosen holder's membership row
# (the Dispo holder and the TC holder).
# D2.3b-2: +1 on both, the lead detail response's prefetch of the Deal's expenses (SQLite measured 49).
HANDOFF_CAP = {"sqlite": 49, "postgresql": 52}


def test_handoff_query_count(h, django_assert_max_num_queries):
    s = h
    cap = HANDOFF_CAP["postgresql" if connection.vendor == "postgresql" else "sqlite"]
    with django_assert_max_num_queries(cap):
        res = post(s, "admin", uc(s), 1, form(s, note="n"), request_id=str(uuid.uuid4()))
    assert res.status_code == 200, res.json()


def test_handoff_query_count_does_not_grow_with_company_size(h):
    s = h
    with CaptureQueriesContext(connection) as small:
        assert post(s, "admin", uc(s), 1, form(s)).status_code == 200
    second = post_lead(s, "admin", first_name="Two", assign_to=str(s["user"].pk)).json()["id"]
    for i in range(15):
        give(s["member"](s["c1"], f"extra{i}@example.com", "user"), "operations", "tc")
        DealType.objects.create(company=s["c1"], key=f"extra_{i}", label=f"Extra {i}", position=30 + i)
    with CaptureQueriesContext(connection) as large:
        assert post(s, "admin", uc(s), 1, form(s), lead=second).status_code == 200
    assert len(large) == len(small), (len(small), len(large))


# --- move-forms definition and OpenAPI ------------------------------------------------------------------


def definition(s, who="admin"):
    res = api(s, who).get(reverse("move-forms", kwargs={"company_id": s["c1"].pk}))
    assert res.status_code == 200
    gate = next(g for g in res.json()["gates"] if g["key"] == "under_contract")
    return gate, {f["name"]: f for f in gate["form"]["fields"]}


def test_the_published_form_matches_the_server_rules(h):
    s = h
    gate, f = definition(s)
    assert gate["supported"] is True and gate["refusal_code"] is None
    contract, listing = {"field": "deal_type", "option_flag": "contract_fields"}, {"field": "deal_type",
                                                                                     "option_flag": "listing_fields"}
    assert {n: (x["type"], x["required"], x["applies_when"]) for n, x in f.items()} == {
        "deal_type": ("choice", "yes", None),
        "contract_price": ("decimal", "yes", contract), "listed_at": ("decimal", "yes", listing),
        "projected_fee": ("decimal", "yes", None), "scheduled_closing_date": ("date", "no", None),
        "contract_sent_on": ("date", "no", contract), "listing_agreement_sent_on": ("date", "no", listing),
        "dispo": ("member", "conditional", None), "tc": ("member", "yes", None), "note": ("text", "no", None),
    }
    assert f["dispo"]["required_when"] == contract and f["dispo"]["otherwise_required"] == "no"
    flags = {o["key"]: (o["contract_fields"], o["listing_fields"]) for o in f["deal_type"]["options"]}
    assert flags["retail_listing"] == (False, True)
    assert all(v == (True, False) for k, v in flags.items() if k != "retail_listing")


def test_member_options_are_exactly_the_accepted_holders(h):
    s = h
    _, f = definition(s)
    assert {o["id"] for o in f["dispo"]["options"]} == {str(s["dispo"].pk), str(s["dispo2"].pk)}
    assert {o["id"] for o in f["tc"]["options"]} == {str(s["coord"].pk), str(s["coord2"].pk)}
    for o in f["dispo"]["options"] + f["tc"]["options"]:
        assert o["key"] == o["id"] and o["label"]
    # every offered member is accepted, and nobody else of the company is
    for member in CompanyMembership.objects.filter(company=s["c1"]):
        for name, role in (("dispo", "operations"), ("tc", "tc")):
            offered = str(member.pk) in {o["id"] for o in f[name]["options"]}
            from apps.leads import seats
            try:
                seats.handoff_holder(s["c1"].pk, role, member.pk)
                accepted = True
            except Exception:
                accepted = False
            assert offered is accepted, (member.user.email, name)


def test_the_schema_documents_the_handoff():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    submission = components["MoveFormSubmission"]["properties"]
    assert {"deal_type", "contract_price", "listed_at", "projected_fee", "scheduled_closing_date", "contract_sent_on",
            "listing_agreement_sent_on", "dispo", "tc"} <= set(submission)
    assert "fields" in components["MoveBlocked"]["properties"]
    assert "fields" not in components["MoveBlocked"].get("required", [])
    assert {"contract_fields", "listing_fields"} <= set(components["MoveFormOption"]["properties"])
    assert "applies_when" in components["MoveFormField"]["properties"]
    move = schema["paths"]["/api/v1/companies/{company_id}/leads/{lead_id}/move/"]["post"]
    text = move["responses"]["409"]["description"]
    for code in ("deal_already_open", "recontract_not_supported", "seat_already_held"):
        assert code in text
