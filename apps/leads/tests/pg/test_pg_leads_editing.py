"""
Stage L1b-1 on PostgreSQL: lead mutations under real overlap.

One transaction ("holder") runs a mutation and stops at a Gate, uncommitted, holding the lead's row
lock (``FOR NO KEY UPDATE``). The other ("waiter") starts on its own verified connection with the
SAME expected_version; the test waits until PostgreSQL (``pg_blocking_pids``) reports it blocked on
``leads_lead`` by the holder, then lets the holder commit. The waiter then re-reads the locked row
and must see the holder's result: exactly one change wins, no lost update, no stray history.
Nothing relies on sleeping; deadlock retry is off, so a lock-order fault would surface.
"""

import time

import pytest

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.common import retry
from apps.leads import editing, services
from apps.leads.models import Lead, LeadEvent, LeadStageHistory
from apps.members.tests.pg.support import hold
from apps.pipelines.models import Stage

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]



def settled(harness):
    """Every worker finished; none of their connections (or open transactions) is left."""
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"
    # A closed connection leaves pg_stat_activity a moment later: poll, as Harness.close() does.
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
    created = services.create_lead(
        Actor.api(member), member.company_id, get_effective(member),
        services.NewLead(first_name="Pat", phone="(312) 555-0101", assign_to=crm["user"].pk),
    )
    crm["lead"] = created.lead
    return crm


def call(s, who, func, *args):
    member = s[who]
    return lambda: func(Actor.api(member), member.company_id, get_effective(member), s["lead"].pk, *args)


def edit(s, who, version, **changes):
    return call(s, who, editing.update_lead, version, changes)


def move(s, who, version, stage_key):
    target = Stage.objects.get(company=s["c1"], board__key="active_leads", key=stage_key)
    return call(s, who, editing.move_lead, version, target.board_id, target.pk)


def race(harness, holder_call, waiter_call):
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    # pg_stat_activity truncates long statements, so only the start of the locking SELECT is visible.
    assert query.startswith('SELECT "leads_lead"."id"'), query
    gate.open()
    return holder, waiter


def code(error):
    return getattr(error, "code", None)


def test_two_edits_with_the_same_version_exactly_one_wins(harness, lead):
    s = lead
    holder, waiter = race(harness, edit(s, "admin", 1, temperature="hot"), edit(s, "user", 1, temperature="cold"))
    assert holder.result().changed
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    row = Lead.objects.get(pk=s["lead"].pk)
    assert (row.temperature, row.version) == ("hot", 2)
    assert LeadEvent.objects.filter(lead=row, kind="lead_updated").count() == 1
    evidence("two edits at version 1: the waiter blocked on the lead row, then got version_conflict (current 2)")


@pytest.mark.parametrize("first", ["move", "edit"])
def test_a_move_and_an_edit_at_once_lose_nothing(harness, lead, first):
    s = lead
    calls = {"move": move(s, "admin", 1, "discovery"), "edit": edit(s, "user", 1, arv="250000")}
    second = "edit" if first == "move" else "move"
    holder, waiter = race(harness, calls[first], calls[second])
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    row = Lead.objects.get(pk=s["lead"].pk)
    moved = first == "move"
    assert row.version == 2
    assert (row.stage.key == "discovery") is moved and (row.arv is not None) is not moved
    assert LeadStageHistory.objects.filter(lead=row).count() == (2 if moved else 1)
    assert LeadEvent.objects.filter(lead=row, kind="stage_changed").count() == (1 if moved else 0)
    assert LeadEvent.objects.filter(lead=row, kind="lead_updated").count() == (0 if moved else 1)
    evidence(f"{first} then {second} at version 1: one applied, the other version_conflict; history consistent")


def test_two_moves_write_one_history_row(harness, lead):
    s = lead
    holder, waiter = race(harness, move(s, "admin", 1, "discovery"), move(s, "user", 1, "contact_made"))
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict)
    row = Lead.objects.get(pk=s["lead"].pk)
    assert row.stage.key == "discovery" and LeadStageHistory.objects.filter(lead=row).count() == 2


def test_an_edit_waiting_on_a_delete_finds_no_lead(harness, lead):
    """READ COMMITTED re-checks the locked row: once deleted, it is no longer visible (404, not a write)."""
    s = lead
    holder, waiter = race(harness, call(s, "admin", editing.delete_lead, 1), edit(s, "user", 1, temperature="hot"))
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert code(error) == "lead_not_found"
    row = Lead.objects.get(pk=s["lead"].pk)
    assert row.deleted_at is not None and row.temperature == "" and row.version == 2
    assert not LeadEvent.objects.filter(lead=row, kind="lead_updated").exists()
    evidence("edit waiting on a delete: lead_not_found after the delete committed, nothing written")


def test_two_archives_at_once_write_one_event(harness, lead):
    s = lead
    holder, waiter = race(harness, call(s, "admin", editing.archive_lead, 1), call(s, "user", editing.archive_lead, 1))
    assert holder.result().changed
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert LeadEvent.objects.filter(lead=s["lead"], kind="lead_archived").count() == 1


def test_an_edit_takes_no_counter_lock(harness, lead):
    """A lead mutation writes no phone, so a creation in the same company does not wait for it."""
    s = lead
    holder, gate = hold(harness, "holder", edit(s, "admin", 1, temperature="hot"))
    member = s["admin"]
    other = harness.start("create", lambda: services.create_lead(
        Actor.api(member), member.company_id, get_effective(member), services.NewLead(first_name="New"),
    ))
    assert harness.blocked_or_done(other, holder) == "done"
    assert other.result().lead.number == 2
    gate.open()
    holder.result()
    settled(harness)


def test_the_activity_timeline_union_runs_on_postgresql(lead):
    """The UNION ALL of events and stage history (typed NULL columns, positional ORDER BY) on PostgreSQL."""
    from apps.leads import timeline

    s = lead
    move(s, "admin", 1, "discovery")()
    edit(s, "user", 2, arv="250000.50")()
    rows = list(timeline.activity(Lead.objects.get(pk=s["lead"].pk)))
    stamps = [r[2] for r in rows]
    assert stamps == sorted(stamps, reverse=True)
    items = timeline.render(rows)
    kinds = [(i["type"], i["kind"]) for i in items]
    assert kinds[0] == ("event", "lead_updated")
    assert {("stage_history", "stage_changed"), ("stage_history", "stage_entered"), ("event", "stage_changed"),
            ("event", "lead_created"), ("event", "seat_assigned")} <= set(kinds)
    assert items[0]["data"]["changes"] == {"arv": {"old": None, "new": "250000.50"}}
    moved = next(i for i in items if i["type"] == "stage_history" and i["kind"] == "stage_changed")
    assert moved["data"]["to_stage"]["key"] == "discovery" and moved["actor"]["membership_id"] == str(s["admin"].pk)
