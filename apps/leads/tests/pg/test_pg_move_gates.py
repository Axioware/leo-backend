"""
Stage D2.2c-2 Phase 2 on PostgreSQL: the gate record's database guarantees and gated moves under
real overlap.

Integrity (each statement in a savepoint; everything rolls back): the composite foreign keys
(company, lead, history, note, reason with its kind, category, reason with its category, deal,
actor), the option and note/history keys they need, the checks, the partial unique index on
(company, request id), and the append-only trigger. Rows are written with ``bulk_create`` or raw
SQL, which skip ``save()``, so a refusal comes from the database.

Concurrency (the ``Harness``: a holder stops at a Gate with its locks held, uncommitted; PostgreSQL's
``pg_blocking_pids`` must report the waiter blocked by it; deadlock retry is off, so a lock-order
fault would surface; workers run with ``lock_timeout``):

  * the same request id twice at once (same lead: one write, one replay; another lead: one write,
    one request_id_conflict; the first rolled back: the second runs normally);
  * two gated moves, and a gated and a plain move, on one lead (one wins, one version_conflict);
  * a gated move against company-first writers: an option Disable, an access-level demotion, a
    suspension, move-option seeding (serialised on the company row; the move re-reads after it);
  * a gated move against the lead-first seat path (company FOR SHARE on both sides: no deadlock);
  * a real constraint failure mid-transaction rolls back every write.
"""

import importlib
import time
import uuid

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.access.tests.pg.pg_schema import rows
from apps.accounts.models import Company, CompanyMembership
from apps.common import retry
from apps.deal_settings.defaults import ensure_default_deal_types, ensure_default_move_options
from apps.deal_settings.models import CancellationCategory, CancellationReason, DealType, MoveReason
from apps.deals.models import Deal
from apps.leads import editing, move_gates, services
from apps.leads.models import Lead, LeadEvent, LeadGateRecord, LeadNote, LeadStageHistory
from apps.members.tests.pg.support import hold
from apps.pipelines.models import Stage

pytestmark = [pytest.mark.pg]

FOREIGN_KEY, UNIQUE, CHECK, TRIGGER = "23503", "23505", "23514", "23000"
MIGRATION = importlib.import_module("apps.leads.migrations.0005_leadgaterecord")


# --- shared -------------------------------------------------------------------------------------


def stage(s, board, key, company="c1"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board, key=key)


def new_lead(s, who="admin", company="c1", first_name="Pat", assign_to=None):
    member = s[who]
    return services.create_lead(
        Actor.api(member), member.company_id, get_effective(member),
        services.NewLead(first_name=first_name, assign_to=assign_to),
    ).lead


def gated(s, who, lead_id, target, version, form, request_id=None):
    """``move_lead`` with a form, as the API calls it (the permission set read now, in the caller)."""
    member = s[who]
    return lambda: editing.move_lead(
        Actor.api(member), member.company_id, get_effective(CompanyMembership.objects.get(pk=member.pk)),
        lead_id, version, target.board_id, target.pk, "", form=form, request_id=request_id,
    )


def plain(s, who, lead_id, target, version):
    member = s[who]
    return lambda: editing.move_lead(
        Actor.api(member), member.company_id, get_effective(member), lead_id, version, target.board_id, target.pk,
    )


def cold_form(s, key="low_equity", company="c1"):
    return {"gate": "cold", "reason": str(MoveReason.objects.get(company=s[company], kind="cold", key=key).pk)}


def dead_form(s, key="spam", note="Gone"):
    return {"gate": "dead", "reason": str(MoveReason.objects.get(company=s["c1"], kind="dead", key=key).pk), "note": note}


def code(error):
    return getattr(error, "code", None)


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause
    return cause


@pytest.fixture
def options(crm):
    for key in ("c1", "c2"):
        ensure_default_move_options(crm[key])
    return crm


# --- structure (no rows) ------------------------------------------------------------------------


def fk_shape(name):
    return rows(
        """
        SELECT c.relname, r.relname, k.confmatchtype::text, k.condeferrable, k.convalidated,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_class r ON r.oid = k.confrelid
        WHERE k.conname = %s AND k.contype = 'f'
        """,
        [name],
    )


@pytest.mark.django_db
def test_every_composite_key_of_the_record_exists_immediate_and_validated():
    assert len(MIGRATION.COMPOSITE_FOREIGN_KEYS) == 8
    for name, (columns, parent, parent_columns) in MIGRATION.COMPOSITE_FOREIGN_KEYS.items():
        assert fk_shape(name) == [("leads_leadgaterecord", parent, "s", False, True, columns, parent_columns)], name


@pytest.mark.django_db
def test_the_key_targets_exist():
    found = {
        name: (table, cols) for table, name, cols in rows(
            """
            SELECT c.relname, k.conname, ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                   JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i)
            FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid WHERE k.contype = 'u'
            """
        )
    }
    assert found["deal_settings_reason_id_kind_unique"] == ("deal_settings_movereason", ["company_id", "id", "kind"])
    assert found["deal_settings_creason_category_id_unique"] == (
        "deal_settings_cancellationreason", ["company_id", "category_id", "id"])
    assert found["leads_note_company_lead_id_unique"] == ("leads_leadnote", ["company_id", "lead_id", "id"])
    assert found["leads_history_company_lead_id_unique"] == ("leads_leadstagehistory", ["company_id", "lead_id", "id"])
    # The one-to-one keys' unique constraints (named by PostgreSQL): found by their columns.
    record_uniques = sorted(cols for table, cols in found.values() if table == "leads_leadgaterecord")
    assert record_uniques == [["deal_id"], ["history_id"]]


@pytest.mark.django_db
def test_the_request_index_is_partial_and_unique():
    [(definition,)] = rows("SELECT indexdef FROM pg_indexes WHERE indexname = 'leads_gaterecord_company_request_unique'")
    assert definition.startswith("CREATE UNIQUE INDEX leads_gaterecord_company_request_unique ON public.leads_leadgaterecord")
    assert "(company_id, request_id)" in definition and definition.endswith("WHERE (request_id IS NOT NULL)")


@pytest.mark.django_db
def test_the_append_only_trigger_uses_the_leads_function():
    assert rows(
        "SELECT t.tgname, p.proname, t.tgenabled FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal AND c.relname = 'leads_leadgaterecord'"
    ) == [("leads_leadgaterecord_append_only_trg", "leads_append_only", "O")]


# --- integrity: what the database refuses ----------------------------------------------------------


@pytest.fixture
def base(options):
    """Two leads in c1 (one moved to Dead with a note through the service), one in c2, and a c2 deal."""
    s = options
    s["a"] = new_lead(s, first_name="A")
    s["b"] = new_lead(s, first_name="B")
    s["x"] = new_lead(s, "other", "c2", first_name="X", assign_to=s["other"].pk)
    gated(s, "admin", s["a"].pk, stage(s, "dead_leads", "dead"), 1, dead_form(s))()
    s["record"] = LeadGateRecord.objects.get(lead=s["a"])
    s["history_a"] = LeadStageHistory.objects.filter(lead=s["a"]).order_by("created_at").first()  # the creation row
    s["history_b"] = LeadStageHistory.objects.get(lead=s["b"])
    s["note_b"] = LeadNote.objects.create(company=s["c1"], lead=s["b"], author=s["admin"], body="b")
    ensure_default_deal_types(s["c2"])
    s["deal_x"] = Deal.objects.create(company=s["c2"], lead=s["x"], deal_type=DealType.objects.get(company=s["c2"], key="cash"))
    return s


def reason(s, kind, key, company="c1"):
    return MoveReason.objects.get(company=s[company], kind=kind, key=key)


def record_row(s, **fields):
    values = dict(
        company=s["c1"], lead=s["a"], history=s["history_a"], gate="cold", source="api", actor=s["admin"],
        move_reason=reason(s, "cold", "low_equity"), move_reason_kind="cold", option_key="low_equity",
        option_label="Low equity", request_fingerprint="a" * 64, created_at=timezone.now(),
    )
    values.update(fields)
    return lambda: LeadGateRecord.objects.bulk_create([LeadGateRecord(**values)])


@pytest.mark.django_db
def test_a_valid_raw_record_is_accepted(base):
    s = base
    record_row(s)()
    assert LeadGateRecord.objects.filter(history=s["history_a"]).exists()


@pytest.mark.django_db
def test_cross_company_and_cross_lead_rows_are_refused(base):
    s = base
    category = CancellationCategory.objects.get(company=s["c1"], key="underwriting")
    cancelled = dict(gate="cancelled", move_reason=None, move_reason_kind=None, option_key="", option_label="",
                     cancellation_category=category, category_key="underwriting", category_label="Underwriting")
    cases = [
        # Another company's lead: its history key fails too, so either may be reported first.
        (None, dict(company=s["c2"], actor=None, source="system", move_reason=reason(s, "cold", "low_equity", "c2"))),
        ("leads_gaterecord_company_history_fk", dict(history=s["history_b"])),  # another lead's history
        ("leads_gaterecord_company_note_fk", dict(note=s["note_b"])),  # another lead's note
        ("leads_gaterecord_company_reason_kind_fk", dict(move_reason=reason(s, "dead", "spam"))),  # a dead reason, kind cold
        ("leads_gaterecord_company_reason_kind_fk", dict(move_reason=reason(s, "cold", "low_equity", "c2"))),
        ("leads_gaterecord_company_category_fk", {**cancelled, "cancellation_category": CancellationCategory.objects.get(
            company=s["c2"], key="underwriting")}),
        ("leads_gaterecord_company_creason_fk", {**cancelled, "option_key": "o", "option_label": "O",
                                                 "cancellation_reason": CancellationReason.objects.get(
                                                     company=s["c1"], category__key="seller_issues", key="other")}),
        ("leads_gaterecord_company_deal_fk", dict(gate="under_contract", move_reason=None, move_reason_kind=None,
                                                  option_key="", option_label="", deal=s["deal_x"])),
        ("leads_gaterecord_company_actor_fk", dict(actor=s["other"])),
    ]
    for constraint, fields in cases:
        refused(FOREIGN_KEY, constraint, record_row(s, **fields))
    evidence("every cross-company / cross-lead / wrong-kind / wrong-category record refused by its composite key")


@pytest.mark.django_db
@pytest.mark.parametrize("fields,constraint", [
    ({"move_reason": None, "move_reason_kind": None}, "leads_gaterecord_fields_by_gate"),
    ({"gate": "dead"}, "leads_gaterecord_fields_by_gate"),  # kind (cold) is not the gate
    ({"option_label": ""}, "leads_gaterecord_option_snapshot"),
    ({"category_key": "x"}, "leads_gaterecord_category_snapshot"),
    ({"request_fingerprint": "abc"}, "leads_gaterecord_fingerprint_length"),
    ({"gate": "bogus"}, None),
    ({"source": "api", "actor": None}, "leads_gaterecord_identity_valid"),
])
def test_checks_refuse_inconsistent_records(base, fields, constraint):
    refused(CHECK, constraint, record_row(base, **fields))


@pytest.mark.django_db
def test_one_record_per_history_row_and_per_company_request_id(base):
    s = base
    refused(UNIQUE, None, record_row(s, history=s["record"].history))  # the one-to-one key (named by PostgreSQL)
    request_id = uuid.uuid4()
    record_row(s, request_id=request_id)()
    refused(UNIQUE, "leads_gaterecord_company_request_unique",
            record_row(s, lead=s["b"], history=s["history_b"], request_id=request_id))
    # Another company may use the same id; any number of records may have none.
    record_row(s, company=s["c2"], lead=s["x"], history=LeadStageHistory.objects.get(lead=s["x"]), actor=s["other"],
               move_reason=reason(s, "cold", "low_equity", "c2"), request_id=request_id)()
    record_row(s, lead=s["b"], history=s["history_b"])()


@pytest.mark.django_db
@pytest.mark.parametrize("statement", [
    "UPDATE leads_leadgaterecord SET option_label = 'x' WHERE id = %s",
    "UPDATE leads_leadgaterecord SET request_id = gen_random_uuid() WHERE id = %s",
    "DELETE FROM leads_leadgaterecord WHERE id = %s",
])
def test_the_record_is_append_only_in_the_database(base, statement):
    s = base
    refused(TRIGGER, None, lambda: sql(statement, [s["record"].pk]))
    assert LeadGateRecord.objects.get(pk=s["record"].pk).option_label == "Spam"


@pytest.mark.django_db
def test_options_notes_and_history_of_a_record_cannot_be_deleted(base):
    """PROTECT-backed keys (deferred) and the history trigger: checked at once with SET CONSTRAINTS."""
    s = base
    record = s["record"]

    def delete(table, pk):
        def run():
            sql("SET CONSTRAINTS ALL IMMEDIATE")
            sql(f"DELETE FROM {table} WHERE id = %s", [pk])
        return run

    refused(FOREIGN_KEY, None, delete("deal_settings_movereason", record.move_reason_id))
    refused(FOREIGN_KEY, None, delete("leads_leadnote", record.note_id))
    refused(TRIGGER, None, delete("leads_leadstagehistory", record.history_id))


@pytest.mark.django_db
def test_a_constraint_failure_mid_move_rolls_everything_back(base, monkeypatch):
    """The record violates a database check after the note and history rows were written: nothing survives."""
    s = base
    real = move_gates.Submission.record

    def broken(self, *args, **kwargs):
        row = real(self, *args, **kwargs)
        row.option_label = ""  # passes save(), refused by leads_gaterecord_option_snapshot
        return row

    monkeypatch.setattr(move_gates.Submission, "record", broken)
    before = (LeadNote.objects.count(), LeadStageHistory.objects.count(), LeadGateRecord.objects.count(), LeadEvent.objects.count())
    version = Lead.objects.get(pk=s["b"].pk).version
    with pytest.raises(IntegrityError) as caught:
        gated(s, "admin", s["b"].pk, stage(s, "dead_leads", "dead"), version, dead_form(s))()
    assert caught.value.__cause__.diag.constraint_name == "leads_gaterecord_option_snapshot"
    after = (LeadNote.objects.count(), LeadStageHistory.objects.count(), LeadGateRecord.objects.count(), LeadEvent.objects.count())
    assert after == before
    row = Lead.objects.get(pk=s["b"].pk)
    assert row.version == version and row.stage.key == "new_leads"


# --- concurrency --------------------------------------------------------------------------------


@pytest.fixture(autouse=False)
def _deadlock_retry_off(monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch, _deadlock_retry_off):
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


def settled(harness):
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"
    deadline = time.monotonic() + WAIT
    while harness.live_backends():
        assert time.monotonic() <= deadline, f"worker connections left open: {harness.live_backends()}"
        time.sleep(0.01)  # pacing of the poll, not a correctness assumption


@pytest.fixture
def two(options):
    s = options
    s["a"] = new_lead(s, first_name="A", assign_to=s["user"].pk)
    s["b"] = new_lead(s, first_name="B", assign_to=s["user"].pk)
    return s


def race(harness, holder_call, waiter_call, waiting_on):
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert query.startswith(waiting_on), query
    gate.open()
    return holder, waiter


ADVISORY = "SELECT pg_advisory_xact_lock"
LEAD_ROW = 'SELECT "leads_lead"."id"'
COMPANY_ROW = 'SELECT status FROM "accounts_company"'


def test_the_same_request_twice_at_once_writes_once_and_replays(harness, two):
    s = two
    request_id, target = uuid.uuid4(), stage(s, "dead_leads", "dead")
    holder, waiter = race(harness, gated(s, "user", s["a"].pk, target, 1, dead_form(s), request_id),
                          gated(s, "user", s["a"].pk, target, 1, dead_form(s), request_id), ADVISORY)
    first, second = holder.result(), waiter.result()
    settled(harness)
    assert first.changed and not first.replayed
    assert second.replayed and not second.changed and second.lead.version == 2
    assert LeadGateRecord.objects.filter(request_id=request_id).count() == 1
    assert LeadNote.objects.filter(lead=s["a"]).count() == 1
    assert LeadStageHistory.objects.filter(lead=s["a"]).count() == 2
    assert LeadEvent.objects.filter(lead=s["a"], kind="stage_changed").count() == 1
    evidence("same request id at once: the second waited on the advisory lock, then replayed; one note/history/record/event")


def test_one_request_id_on_two_leads_at_once_conflicts(harness, two):
    s = two
    request_id, target = uuid.uuid4(), stage(s, "cold_leads", "unresponsive")
    holder, waiter = race(harness, gated(s, "user", s["a"].pk, target, 1, cold_form(s), request_id),
                          gated(s, "user", s["b"].pk, target, 1, cold_form(s), request_id), ADVISORY)
    assert holder.result().changed
    assert code(waiter.failure()) == "request_id_conflict"
    settled(harness)
    b = Lead.objects.get(pk=s["b"].pk)
    assert b.version == 1 and b.stage.key == "new_leads"
    assert LeadGateRecord.objects.filter(request_id=request_id).count() == 1
    evidence("same request id on two leads at once: one write, the other request_id_conflict (lead untouched)")


class _Abort(Exception):
    pass


def test_when_the_first_rolls_back_the_second_runs_normally(harness, two):
    s = two
    request_id, target = uuid.uuid4(), stage(s, "cold_leads", "unresponsive")
    gate = harness.gate()

    def first():
        with transaction.atomic():
            gated(s, "user", s["a"].pk, target, 1, cold_form(s), request_id)()
            gate.pause()
            raise _Abort()

    holder = harness.start("holder", first)
    harness.wait_reached(gate, holder)
    waiter = harness.start("waiter", gated(s, "user", s["a"].pk, target, 1, cold_form(s), request_id))
    harness.wait_blocked(waiter, holder)
    assert harness.waiting_query(waiter).startswith(ADVISORY)
    gate.open()
    assert isinstance(holder.failure(), _Abort)
    result = waiter.result()
    settled(harness)
    assert result.changed and not result.replayed
    assert LeadGateRecord.objects.filter(request_id=request_id).count() == 1


def test_two_gated_moves_with_one_version_one_wins(harness, two):
    s = two
    holder, waiter = race(
        harness, gated(s, "admin", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
        gated(s, "user", s["a"].pk, stage(s, "dead_leads", "dead"), 1, dead_form(s)), LEAD_ROW,
    )
    assert holder.result().changed
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    assert LeadGateRecord.objects.filter(lead=s["a"]).count() == 1 and not LeadNote.objects.filter(lead=s["a"]).exists()
    evidence("two gated moves at version 1 (both hold the company FOR SHARE): the second waited on the lead row, then version_conflict")


@pytest.mark.parametrize("first", ["gated", "plain"])
def test_a_gated_and_a_plain_move_at_once(harness, two, first):
    s = two
    calls = {
        "gated": gated(s, "admin", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
        "plain": plain(s, "user", s["a"].pk, stage(s, "active_leads", "discovery"), 1),
    }
    holder, waiter = race(harness, calls[first], calls["plain" if first == "gated" else "gated"], LEAD_ROW)
    holder.result()
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert LeadGateRecord.objects.filter(lead=s["a"]).count() == (1 if first == "gated" else 0)
    assert Lead.objects.get(pk=s["a"].pk).version == 2


def _company_writer(s, change):
    """A company-first writer, like every option / membership writer: company FOR NO KEY UPDATE, then ``change``."""
    def run():
        with transaction.atomic():
            Company.objects.select_for_update(no_key=True).get(pk=s["c1"].pk)
            change()
    return run


def test_an_option_disabled_first_is_seen_by_the_move(harness, two):
    s = two
    chosen = CancellationReason.objects.get(company=s["c1"], category__key="seller_issues", key="seller_owes_too_much")
    form = {"gate": "cancelled", "category": str(chosen.category_id), "reason": str(chosen.pk)}
    holder, waiter = race(
        harness, _company_writer(s, lambda: CancellationReason.objects.filter(pk=chosen.pk).update(is_enabled=False)),
        gated(s, "user", s["a"].pk, stage(s, "canceled_and_stuck", "cancelled"), 1, form), COMPANY_ROW,
    )
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert code(error) == "move_form_invalid" and error.fields == {"reason": [{"code": "option_disabled"}]}
    assert Lead.objects.get(pk=s["a"].pk).version == 1
    evidence("option disabled first: the move waited on the company row, re-read the option: option_disabled")


def test_a_move_first_keeps_its_option_when_disabled_after(harness, two):
    s = two
    chosen = MoveReason.objects.get(company=s["c1"], kind="cold", key="not_ready")
    holder, waiter = race(
        harness, gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s, "not_ready")),
        _company_writer(s, lambda: MoveReason.objects.filter(pk=chosen.pk).update(is_enabled=False)),
        'SELECT "accounts_company"',
    )
    assert holder.result().changed
    waiter.result()
    settled(harness)
    record = LeadGateRecord.objects.get(lead=s["a"])
    assert record.move_reason_id == chosen.pk and record.option_label == "Not ready"
    assert not MoveReason.objects.get(pk=chosen.pk).is_enabled


def test_a_demotion_committed_first_refuses_the_move(harness, two):
    s = two
    demote = lambda: access_services.change_member_access_level(  # noqa: E731
        Actor.api(s["admin"]), s["c1"].pk, s["user"].pk, "read_only")
    holder, waiter = race(harness, demote, gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
                          COMPANY_ROW)
    holder.result()
    assert code(waiter.failure()) == "not_authorized"
    settled(harness)
    assert Lead.objects.get(pk=s["a"].pk).version == 1 and not LeadGateRecord.objects.exists()
    evidence("demotion first: the move waited on the company row, re-resolved leads.edit: not_authorized")


def test_a_move_first_finishes_before_a_demotion(harness, two):
    s = two
    demote = lambda: access_services.change_member_access_level(  # noqa: E731
        Actor.api(s["admin"]), s["c1"].pk, s["user"].pk, "read_only")
    holder, waiter = race(harness, gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
                          demote, 'SELECT "accounts_company"')
    assert holder.result().changed
    waiter.result()
    settled(harness)
    assert LeadGateRecord.objects.filter(lead=s["a"]).count() == 1
    assert CompanyMembership.objects.get(pk=s["user"].pk).access_level == "read_only"


def test_a_suspension_committed_first_refuses_the_move(harness, two):
    s = two
    suspend = _company_writer(s, lambda: Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED))
    holder, waiter = race(harness, suspend, gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
                          COMPANY_ROW)
    holder.result()
    assert code(waiter.failure()) == "company_suspended"
    settled(harness)
    assert Lead.objects.get(pk=s["a"].pk).version == 1


def test_move_option_seeding_and_a_gated_move_are_serialised(harness, two):
    s = two
    holder, waiter = race(
        harness, gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
        lambda: ensure_default_move_options(s["c1"]), 'SELECT "accounts_company"',
    )
    assert holder.result().changed
    assert waiter.result() == []  # nothing missing: seeding adds nothing
    settled(harness)


@pytest.mark.parametrize("first", ["gated", "seat"])
def test_a_gated_move_and_a_seat_change_do_not_deadlock(harness, two, first):
    """Company-first gated path against the lead-first seat path: both share the company row."""
    s = two
    s["admin2"] = s["member"](s["c1"], "admin2@example.com", "admin")
    calls = {
        "gated": gated(s, "admin", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)),
        "seat": lambda: editing.assign_seat(
            Actor.api(s["admin2"]), s["c1"].pk, get_effective(s["admin2"]), s["a"].pk, 1, "tc", s["user"].pk),
    }
    holder, waiter = race(harness, calls[first], calls["seat" if first == "gated" else "gated"], LEAD_ROW)
    holder.result()
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert Lead.objects.get(pk=s["a"].pk).version == 2
    evidence(f"{first} first: the other waited on the lead row only (company FOR SHARE is shared), no deadlock")


def test_another_companys_gated_moves_do_not_wait(harness, two):
    s = two
    s["x"] = new_lead(s, "other", "c2", first_name="X", assign_to=s["other"].pk)
    holder, gate = hold(harness, "holder", gated(s, "user", s["a"].pk, stage(s, "cold_leads", "unresponsive"), 1, cold_form(s)))
    other = harness.start("other", gated(s, "other", s["x"].pk, stage(s, "cold_leads", "unresponsive", "c2"), 1,
                                         cold_form(s, company="c2"), uuid.uuid4()))
    assert other.result().changed  # finished while the c1 move still holds its locks
    gate.open()
    assert holder.result().changed
    settled(harness)
