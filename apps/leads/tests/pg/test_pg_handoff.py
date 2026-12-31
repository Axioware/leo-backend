"""
Stage D2.2c-3 H3 on PostgreSQL: the Under Contract hand-off under concurrency, and the database's own
guarantees for the rows it writes.

The hand-off is a gated move: company FOR SHARE, actor re-read, request-id advisory lock (and replay),
lead FOR NO KEY UPDATE with the expected version, then the form: DealType, holders FOR SHARE with their
job roles, the lead's Deals and seats, then the writes (Deal, seats, note, history, gate record, lead,
events). These tests show, with PostgreSQL's own lock waits:

* the same request twice at once writes one Deal and replays;
* two hand-offs of one lead at one version: one wins, the other ``version_conflict`` (one Deal);
* a hand-off and an ordinary seat change (lead-first) do not deadlock;
* a job role taken away first refuses the hand-off (``seat_holder_ineligible``); a hand-off first keeps its
  seat while the job-role removal waits on the company row and then completes;
* a hand-off and a Cancelled move of one lead serialise on the lead row;
* the one-open-Deal index refuses a second open Deal even when the service checks are bypassed;
* a failure after the Deal insert rolls back every row on PostgreSQL.
"""

import uuid

import pytest
from django.db import IntegrityError, transaction

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import evidence
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole
from apps.accounts.services import assign_job_role, ensure_default_job_roles, unassign_member_job_role
from apps.deal_settings.defaults import ensure_default_deal_types
from apps.deal_settings.models import CancellationReason, DealType
from apps.deals.models import Deal
from apps.leads import editing, move_gates
from apps.leads.models import Lead, LeadEvent, LeadGateRecord, LeadNote, LeadSeat, LeadStageHistory
from apps.members.tests.pg.support import hold

from .test_pg_move_gates import (  # noqa: F401  (fixtures used by name)
    ADVISORY, COMPANY_ROW, LEAD_ROW, _deadlock_retry_off, code, gated, harness, new_lead, options, race, settled,
    stage,
)

pytestmark = [pytest.mark.pg]


def give(member, *slugs):
    for slug in slugs:
        assign_job_role(member, JobRole.objects.get(company=member.company, slug=slug))
    return member


@pytest.fixture
def ho(options):
    s = options
    for key in ("c1", "c2"):
        ensure_default_deal_types(s[key])
        ensure_default_job_roles(s[key])
    m = s["member"]
    s["dispo"] = give(m(s["c1"], "dispo@example.com", "user"), "operations")
    s["coord"] = give(m(s["c1"], "coord@example.com", "user"), "tc")
    s["admin2"] = m(s["c1"], "admin2@example.com", "admin")
    s["a"] = new_lead(s, first_name="A", assign_to=s["user"].pk)
    return s


def uc(s):
    return stage(s, "under_contract", "under_contract")


def form(s, key="cash", **changes):
    base = {"gate": "under_contract", "deal_type": str(DealType.objects.get(company=s["c1"], key=key).pk),
            "contract_price": "150000", "projected_fee": "12000", "dispo": str(s["dispo"].pk),
            "tc": str(s["coord"].pk)}
    base.update(changes)
    return base


def cancel_form(s):
    chosen = CancellationReason.objects.filter(company=s["c1"], is_enabled=True).select_related("category").first()
    return {"gate": "cancelled", "category": str(chosen.category_id), "reason": str(chosen.pk)}


def handoff(s, who="admin", version=1, request_id=None, **changes):
    return gated(s, who, s["a"].pk, uc(s), version, form(s, **changes), request_id)


def snapshot():
    return (Deal.objects.count(), LeadSeat.objects.count(), LeadNote.objects.count(),
            LeadStageHistory.objects.count(), LeadGateRecord.objects.count(), LeadEvent.objects.count())


def test_the_same_handoff_twice_at_once_writes_one_deal_and_replays(harness, ho):
    s = ho
    request_id = uuid.uuid4()
    holder, waiter = race(harness, handoff(s, request_id=request_id), handoff(s, request_id=request_id), ADVISORY)
    first, second = holder.result(), waiter.result()
    settled(harness)
    assert first.changed and not first.replayed
    assert second.replayed and not second.changed and second.lead.version == 2
    assert Deal.objects.filter(lead=s["a"]).count() == 1
    assert LeadGateRecord.objects.filter(request_id=request_id).count() == 1
    assert LeadSeat.objects.filter(lead=s["a"], role__in=["operations", "tc"]).count() == 2
    evidence("same hand-off request at once: the second waited on the advisory lock, then replayed; one Deal")


def test_two_handoffs_at_one_version_one_wins(harness, ho):
    s = ho
    holder, waiter = race(harness, handoff(s), handoff(s, who="admin2", key="cash_mls"), LEAD_ROW)
    assert holder.result().changed
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    deal = Deal.objects.get(lead=s["a"])
    assert deal.deal_type_key == "cash"
    assert LeadGateRecord.objects.filter(lead=s["a"]).count() == 1
    evidence("two hand-offs at version 1: the second waited on the lead row, then version_conflict; one Deal")


@pytest.mark.parametrize("first", ["handoff", "seat"])
def test_a_handoff_and_an_ordinary_seat_change_do_not_deadlock(harness, ho, first):
    s = ho
    calls = {
        "handoff": handoff(s),
        "seat": lambda: editing.assign_seat(
            Actor.api(s["admin2"]), s["c1"].pk, get_effective(s["admin2"]), s["a"].pk, 1, "manager", s["user"].pk),
    }
    holder, waiter = race(harness, calls[first], calls["seat" if first == "handoff" else "handoff"], LEAD_ROW)
    holder.result()
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert Lead.objects.get(pk=s["a"].pk).version == 2
    assert Deal.objects.filter(lead=s["a"]).count() == (1 if first == "handoff" else 0)
    evidence(f"{first} first: the other waited on the lead row only, no deadlock")


def _take_operations_role(s):
    role = JobRole.objects.get(company=s["c1"], slug="operations")
    return lambda: unassign_member_job_role(Actor.api(s["admin2"]), s["c1"].pk, s["dispo"].pk, role.pk)


def test_a_job_role_removed_first_refuses_the_handoff(harness, ho):
    s = ho
    before = snapshot()
    holder, waiter = race(harness, _take_operations_role(s), handoff(s), COMPANY_ROW)
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, move_gates.MoveFormInvalid)
    assert error.fields == {"dispo": [{"code": "seat_holder_ineligible"}]}
    assert snapshot() == before and Lead.objects.get(pk=s["a"].pk).version == 1
    evidence("job role removed first: the hand-off waited on the company row, re-read the holder: seat_holder_ineligible")


def test_a_handoff_first_finishes_before_the_job_role_removal(harness, ho):
    s = ho
    holder, waiter = race(harness, handoff(s), _take_operations_role(s), 'SELECT "accounts_company"')
    assert holder.result().changed
    waiter.result()
    settled(harness)
    assert LeadSeat.objects.get(lead=s["a"], role="operations").membership_id == s["dispo"].pk
    assert not MembershipJobRole.objects.filter(membership=s["dispo"], job_role__slug="operations").exists()
    evidence("hand-off first: the job-role removal waited on the company row, then completed; the seat stays")


def test_a_handoff_and_a_cancelled_move_of_one_lead_serialise(harness, ho):
    s = ho
    cancelled = gated(s, "admin2", s["a"].pk, stage(s, "canceled_and_stuck", "cancelled"), 1, cancel_form(s))
    holder, waiter = race(harness, handoff(s), cancelled, LEAD_ROW)
    assert holder.result().changed
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert Deal.objects.get(lead=s["a"]).status == Deal.Status.OPEN


def test_a_cancelled_move_after_the_handoff_cancels_its_deal(harness, ho):
    s = ho
    handoff(s)()
    cancelled = gated(s, "admin2", s["a"].pk, stage(s, "canceled_and_stuck", "cancelled"), 2, cancel_form(s))
    result = cancelled()
    assert result.changed
    deal = Deal.objects.get(lead=s["a"])
    assert deal.status == Deal.Status.CANCELLED and deal.cancelled_at is not None
    assert set(LeadSeat.objects.filter(lead=s["a"]).values_list("role", flat=True)) >= {"operations", "tc"}


def test_the_one_open_deal_index_refuses_a_second_open_deal(harness, ho):
    s = ho
    handoff(s)()
    deal = Deal.objects.get(lead=s["a"])
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        Deal.objects.create(company=s["c1"], lead=deal.lead, deal_type=deal.deal_type, contract_price=1,
                            projected_fee=1)
    assert caught.value.__cause__.diag.constraint_name == "deals_deal_one_open_per_lead"


def test_a_failure_after_the_deal_insert_rolls_everything_back(harness, ho, monkeypatch):
    s = ho
    before = snapshot()

    def boom(*args, **kwargs):
        raise RuntimeError("history write failed")

    # ``_write_move`` writes the history, gate record, Lead and events: after the Deal and seat inserts.
    monkeypatch.setattr(editing, "_write_move", boom)
    with pytest.raises(RuntimeError):
        handoff(s)()
    assert snapshot() == before
    lead = Lead.objects.get(pk=s["a"].pk)
    assert lead.version == 1 and lead.stage.board.kind == "sales"
    assert CompanyMembership.objects.filter(pk=s["dispo"].pk).exists()
