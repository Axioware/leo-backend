"""
Stage L1b-2 on PostgreSQL: seat changes under real overlap.

Lock order of a seat change (``editing._seat_locked`` and ``seats``): lead row FOR NO KEY UPDATE ->
company row FOR SHARE -> holder membership row FOR SHARE. Access changes and member removal lock
the company row (FOR NO KEY UPDATE) and then membership rows, and never a lead, so the order is
global and acyclic. One transaction ("holder") stops at a Gate, uncommitted, holding its locks;
the other must be reported blocked by PostgreSQL (``pg_blocking_pids``) on the expected row before
the holder commits. Nothing relies on sleeping; deadlock retry is off.
"""

import time

import pytest
from django.db import transaction

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.accounts.models import CompanyMembership
from apps.common import retry
from apps.leads import editing, services
from apps.leads.models import Lead, LeadEvent, LeadSeat
from apps.members.tests.pg.support import expected_version, hold, remove

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def settled(harness):
    """Every worker finished; none of their connections (or open transactions) is left."""
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"
    deadline = time.monotonic() + WAIT
    while harness.live_backends():
        assert time.monotonic() <= deadline, f"worker connections left open: {harness.live_backends()}"
        time.sleep(0.01)  # pacing of the poll, not a correctness assumption
    pids = [w.pid for w in harness.workers if w.pid is not None]
    assert not sql(
        "SELECT pid FROM pg_stat_activity WHERE pid = ANY(%s) AND state LIKE 'idle in transaction%%'", [pids],
    )


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.fixture
def lead(crm):
    member = crm["admin"]
    crm["lead"] = services.create_lead(
        Actor.api(member), member.company_id, get_effective(member), services.NewLead(first_name="Pat"),
    ).lead
    return crm


def assign(s, version, role, holder, who="admin"):
    member = s[who]
    return lambda: editing.assign_seat(
        Actor.api(member), member.company_id, get_effective(member), s["lead"].pk, version, role, s[holder].pk,
    )


def edit(s, version, who="admin", **changes):
    member = s[who]
    return lambda: editing.update_lead(
        Actor.api(member), member.company_id, get_effective(member), s["lead"].pk, version, changes,
    )


def blocked_on(harness, waiter, holder, table):
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert f'"{table}"' in query, query


def test_two_assignments_at_the_same_version_exactly_one_wins(harness, lead):
    s = lead
    holder, gate = hold(harness, "holder", assign(s, 1, "sales", "user"))
    waiter = harness.start("waiter", assign(s, 1, "sales", "user2"))
    blocked_on(harness, waiter, holder, "leads_lead")
    gate.open()
    assert holder.result().changed
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    assert list(LeadSeat.objects.filter(lead=s["lead"]).values_list("role", "membership_id")) == [("sales", s["user"].pk)]
    assert LeadEvent.objects.filter(lead=s["lead"], kind="seat_assigned").count() == 1
    evidence("two assignments at version 1: the waiter blocked on the lead row, then version_conflict")


@pytest.mark.parametrize("first", ["assign", "edit"])
def test_an_assignment_and_an_edit_at_once(harness, lead, first):
    s = lead
    calls = {"assign": assign(s, 1, "tc", "user"), "edit": edit(s, 1, temperature="hot")}
    second = "edit" if first == "assign" else "assign"
    holder, gate = hold(harness, "holder", calls[first])
    waiter = harness.start("waiter", calls[second])
    blocked_on(harness, waiter, holder, "leads_lead")
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict)
    row = Lead.objects.get(pk=s["lead"].pk)
    assert row.version == 2
    assert LeadSeat.objects.filter(lead=row).exists() is (first == "assign")
    assert (row.temperature == "hot") is (first == "edit")


def test_a_removal_waits_for_a_held_assignment(harness, lead):
    """The assignment holds the company row FOR SHARE: the removal (FOR NO KEY UPDATE) waits."""
    s = lead
    plan = expected_version(s, "user2")
    holder, gate = hold(harness, "assignment", assign(s, 1, "sales", "user2"))
    removal = harness.start("removal", remove(s, "user2", expected=plan))
    blocked_on(harness, removal, holder, "accounts_company")
    gate.open()
    assert holder.result().changed
    removal.result()
    settled(harness)
    assert CompanyMembership.objects.get(pk=s["user2"].pk).status == "removed"
    # Approved (D7): removal does not clear seats; the seat was valid when it was assigned.
    assert LeadSeat.objects.get(lead=s["lead"], role="sales").membership_id == s["user2"].pk
    evidence("removal waited on the company row until the assignment committed")


def test_an_assignment_waiting_on_a_removal_refuses_the_removed_holder(harness, lead):
    s = lead
    plan = expected_version(s, "user2")
    holder, gate = hold(harness, "removal", remove(s, "user2", expected=plan))
    waiter = harness.start("assignment", assign(s, 1, "sales", "user2"))
    blocked_on(harness, waiter, holder, "accounts_company")
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert getattr(error, "code", None) == "seat_holder_not_found"
    assert not LeadSeat.objects.filter(lead=s["lead"]).exists()
    assert Lead.objects.get(pk=s["lead"].pk).version == 1
    assert not LeadEvent.objects.filter(lead=s["lead"], kind="seat_assigned").exists()
    evidence("assignment waited on the company row behind the removal, then seat_holder_not_found")


def test_a_held_assignment_holds_the_holder_row(harness, lead):
    """The holder's membership row is FOR SHARE: a direct FOR UPDATE on it must wait."""
    s = lead
    holder, gate = hold(harness, "assignment", assign(s, 1, "sales", "user2"))
    def probe_call():
        with transaction.atomic():
            return list(CompanyMembership.objects.select_for_update().filter(pk=s["user2"].pk).values_list("pk", flat=True))

    probe = harness.start("probe", probe_call)
    blocked_on(harness, probe, holder, "accounts_companymembership")
    gate.open()
    holder.result()
    probe.result()
    settled(harness)


def test_a_seat_change_takes_no_counter_lock(harness, lead):
    s = lead
    holder, gate = hold(harness, "assignment", assign(s, 1, "sales", "user"))
    member = s["admin"]
    other = harness.start("create", lambda: services.create_lead(
        Actor.api(member), member.company_id, get_effective(member), services.NewLead(first_name="New"),
    ))
    assert harness.blocked_or_done(other, holder) == "done"
    assert other.result().lead.number == 2
    gate.open()
    holder.result()
    settled(harness)
