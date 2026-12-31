"""
Stage D2.2c-2 Phase 1 on PostgreSQL: what the DATABASE refuses for deals, independently of the
models; two open deals for one lead at once; and deals.0001's reverse.

Rows are written with ``bulk_create`` or raw SQL (which skip ``save()``, its
``check_same_company`` and the copied key), so a refusal here comes from a composite foreign key,
a unique / check constraint, the partial unique index or the ``deals_deal_guard`` trigger. Written
in D2.2c-2 Phase 1; NOT run until a PostgreSQL run is separately approved.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.utils import timezone

from apps.access.tests.pg.concurrency import Harness, evidence, sqlstate
from apps.access.tests.pg.pg_schema import fingerprint, guarded_migrate, pending_forward, planned, rows, table_names
from apps.accounts.models import Company, CompanyMembership, User
from apps.common import retry
from apps.deal_settings.defaults import ensure_default_deal_types
from apps.deal_settings.models import DealType
from apps.deals.models import Deal
from apps.leads.models import Lead
from apps.members.tests.pg.support import hold
from apps.pipelines.defaults import ensure_default_boards
from apps.pipelines.models import Stage

FOREIGN_KEY, UNIQUE, CHECK, TRIGGER = "23503", "23505", "23514", "23000"
COMPOSITE = {
    "deals_deal_company_lead_fk": (["company_id", "lead_id"], "leads_lead", ["company_id", "id"]),
    "deals_deal_company_type_key_fk": (
        ["company_id", "deal_type_id", "deal_type_key"], "deal_settings_dealtype", ["company_id", "id", "key"],
    ),
    "deals_deal_company_opened_by_fk": (
        ["company_id", "opened_by_id"], "accounts_companymembership", ["company_id", "id"],
    ),
}


def refused(sqlstate_, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate_, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause
    return cause


def execute(statement, params=None):
    def run():
        with connection.cursor() as cur:
            cur.execute(statement, params)
    return run


def fk_shape(name):
    return rows(
        """
        SELECT r.relname, k.confmatchtype::text, k.condeferrable, k.confupdtype::text, k.confdeltype::text,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_class r ON r.oid = k.confrelid
        WHERE k.conname = %s AND k.contype = 'f' AND c.relname = 'deals_deal'
        """,
        [name],
    )


def make_company(slug):
    c = Company.objects.create(name=slug.title(), slug=slug)
    ensure_default_boards(c)
    ensure_default_deal_types(c)
    return c


def make_lead(c, number=1):
    st = Stage.objects.select_related("board").get(company=c, board__key="active_leads", key="new_leads")
    return Lead.objects.create(company=c, number=number, board=st.board, stage=st, stage_entered_at=timezone.now())


def dtype(c, key):
    return DealType.objects.get(company=c, key=key)


@pytest.fixture
def s():
    a, b = make_company("alpha"), make_company("beta")
    return {
        "a": a, "b": b, "lead": make_lead(a), "lead_b": make_lead(b),
        "member": CompanyMembership.objects.create(company=a, user=User.objects.create_user(email="a@example.com", password="pw-12345!x")),
        "member_b": CompanyMembership.objects.create(company=b, user=User.objects.create_user(email="b@example.com", password="pw-12345!x")),
    }


def raw_deal(company, lead, deal_type, **fields):
    now = timezone.now()
    values = dict(company=company, lead=lead, deal_type=deal_type, deal_type_key=deal_type.key,
                  opened_at=now, created_at=now, updated_at=now)
    values.update(fields)
    return lambda: Deal.objects.bulk_create([Deal(**values)])


# --- structure ------------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("name", sorted(COMPOSITE))
def test_composite_foreign_keys_are_immediate_simple_no_action(name):
    columns, parent, parent_columns = COMPOSITE[name]
    # match type 's' (SIMPLE), not deferrable, ON UPDATE / ON DELETE NO ACTION ('a')
    assert fk_shape(name) == [(parent, "s", False, "a", "a", columns, parent_columns)]


@pytest.mark.pg
@pytest.mark.django_db
def test_the_partial_unique_index_covers_open_deals_only():
    (indexdef,), = rows("SELECT indexdef FROM pg_indexes WHERE indexname = 'deals_deal_one_open_per_lead'")
    assert indexdef == (
        "CREATE UNIQUE INDEX deals_deal_one_open_per_lead ON public.deals_deal USING btree (lead_id) "
        "WHERE ((status)::text = 'open'::text)"
    )


@pytest.mark.pg
@pytest.mark.django_db
def test_the_guard_trigger_exists():
    assert rows(
        "SELECT t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relname = 'deals_deal' AND NOT t.tgisinternal"
    ) == [(
        "deals_deal_guard_trg",
        "CREATE TRIGGER deals_deal_guard_trg BEFORE DELETE OR UPDATE ON public.deals_deal "
        "FOR EACH ROW EXECUTE FUNCTION deals_deal_guard()",
        "O",
    )]


# --- cross-company and the copied key -------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_the_database_refuses_relations_from_another_company(s):
    a, b = s["a"], s["b"]
    refused(FOREIGN_KEY, "deals_deal_company_lead_fk", raw_deal(a, s["lead_b"], dtype(a, "cash")))
    refused(FOREIGN_KEY, "deals_deal_company_type_key_fk", raw_deal(a, s["lead"], dtype(b, "cash")))
    refused(FOREIGN_KEY, "deals_deal_company_opened_by_fk",
            raw_deal(a, s["lead"], dtype(a, "cash"), opened_by=s["member_b"]))
    raw_deal(a, s["lead"], dtype(a, "cash"), opened_by=s["member"])()


@pytest.mark.pg
@pytest.mark.django_db
def test_the_copied_key_must_be_the_types_key(s):
    a = s["a"]
    # A listing figure on a deal that claims the retail key while its type is Cash: the key FK refuses.
    refused(FOREIGN_KEY, "deals_deal_company_type_key_fk", raw_deal(
        a, s["lead"], dtype(a, "cash"), deal_type_key="retail_listing", listed_at=Decimal("1")))


# --- checks and the partial unique ----------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("key, fields, constraint", [
    ("cash", {"status": "cancelled"}, "deals_deal_status_timestamps"),
    ("cash", {"status": "open", "closed_at": "now"}, "deals_deal_status_timestamps"),
    ("cash", {"status": "archived"}, "deals_deal_status_timestamps"),
    ("cash", {"listed_at": Decimal("1")}, "deals_deal_fields_by_type"),
    ("cash", {"listing_agreement_sent_on": "today"}, "deals_deal_fields_by_type"),
    ("retail_listing", {"contract_price": Decimal("1")}, "deals_deal_fields_by_type"),
    ("retail_listing", {"contract_sent_on": "today"}, "deals_deal_fields_by_type"),
    ("cash", {"contract_price": Decimal("-1")}, "deals_deal_contract_price_non_negative"),
    ("retail_listing", {"listed_at": Decimal("-1")}, "deals_deal_listed_at_non_negative"),
    ("cash", {"projected_fee": Decimal("-1")}, "deals_deal_projected_fee_non_negative"),
    ("cash", {"version": 0}, "deals_deal_version_positive"),
    ("cash", {"status": "closed", "closed_at": "before"}, "deals_deal_closed_after_opened"),
    ("cash", {"status": "cancelled", "cancelled_at": "before"}, "deals_deal_cancelled_after_opened"),
])
def test_checks(s, key, fields, constraint):
    now = timezone.now()
    when = {"now": now, "before": now - timedelta(days=1), "today": now.date()}
    values = {k: when.get(v, v) if isinstance(v, str) and k != "status" else v for k, v in fields.items()}
    refused(CHECK, constraint, raw_deal(s["a"], s["lead"], dtype(s["a"], key), opened_at=now, **values))


@pytest.mark.pg
@pytest.mark.django_db
def test_one_open_deal_per_lead_but_any_number_of_historical_ones(s):
    a, lead, now = s["a"], s["lead"], timezone.now()
    # opened_at is the same instant, so the closing time is never earlier than the opening time.
    raw_deal(a, lead, dtype(a, "cash"), status="cancelled", opened_at=now, cancelled_at=now)()
    raw_deal(a, lead, dtype(a, "cash"), status="closed", opened_at=now, closed_at=now)()
    raw_deal(a, lead, dtype(a, "novation"))()
    refused(UNIQUE, "deals_deal_one_open_per_lead", raw_deal(a, lead, dtype(a, "cash")))
    raw_deal(a, make_lead(a, 2), dtype(a, "cash"))()  # another lead is independent


# --- the guard trigger ----------------------------------------------------------------------

def _update(deal, assignment, params=()):
    return execute(f"UPDATE deals_deal SET {assignment} WHERE id = %s", [*params, deal.pk])


@pytest.mark.pg
@pytest.mark.django_db
def test_no_deal_row_is_ever_deleted(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    cause = refused(TRIGGER, None, execute("DELETE FROM deals_deal WHERE id = %s", [deal.pk]))
    assert "never deleted" in str(cause)


def identity_refused(call):
    cause = refused(TRIGGER, None, call)
    assert "company, lead and opened_at never change" in str(cause)


@pytest.mark.pg
@pytest.mark.django_db
def test_the_company_never_changes_even_while_open(s):
    """
    Only ``company_id`` changes, to another existing company. The BEFORE trigger refuses it (23000)
    before the composite foreign keys are checked; without the trigger's company branch the
    statement would fail with 23503 instead, and this test would fail.
    """
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    identity_refused(_update(deal, "company_id = %s", [s["b"].pk]))
    assert Deal.objects.get(pk=deal.pk).company_id == s["a"].pk


@pytest.mark.pg
@pytest.mark.django_db
def test_the_lead_never_changes_even_while_open(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    identity_refused(_update(deal, "lead_id = %s", [make_lead(s["a"], 2).pk]))  # same company, valid FK


@pytest.mark.pg
@pytest.mark.django_db
def test_opened_at_never_changes_even_while_open(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    identity_refused(_update(deal, "opened_at = opened_at - interval '1 day'"))


# --- type changes on an existing deal -------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_an_open_deal_may_change_type_and_key_together(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"), contract_price=Decimal("10"))
    _update(deal, "deal_type_id = %s, deal_type_key = 'novation'", [dtype(s["a"], "novation").pk])()
    deal.refresh_from_db()
    assert (deal.deal_type.key, deal.deal_type_key, deal.contract_price) == ("novation", "novation", Decimal("10.00"))


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("assignment, other", [
    ("deal_type_key = 'novation'", None),            # key only: no longer the type's key
    ("deal_type_id = %s", "novation"),               # type only: the copied key is stale
    ("deal_type_id = %s, deal_type_key = 'cash'", "novation"),
])
def test_the_copied_key_must_keep_matching_the_type_on_update(s, assignment, other):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    params = [dtype(s["a"], other).pk] if other else []
    refused(FOREIGN_KEY, "deals_deal_company_type_key_fk", _update(deal, assignment, params))
    deal.refresh_from_db()
    assert (deal.deal_type.key, deal.deal_type_key) == ("cash", "cash")


@pytest.mark.pg
@pytest.mark.django_db
def test_a_type_from_another_company_is_refused_on_update(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    refused(FOREIGN_KEY, "deals_deal_company_type_key_fk",
            _update(deal, "deal_type_id = %s, deal_type_key = 'cash'", [dtype(s["b"], "cash").pk]))


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("leftover", ["contract_price = 100", "contract_sent_on = DATE '2026-12-01'"])
def test_contract_to_retail_listing_needs_the_contract_fields_cleared(s, leftover):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    _update(deal, leftover)()
    listing = dtype(s["a"], "retail_listing").pk
    # Invalid: a contract field stays populated under the listing type.
    refused(CHECK, "deals_deal_fields_by_type",
            _update(deal, "deal_type_id = %s, deal_type_key = 'retail_listing', listed_at = 200", [listing]))
    # Valid: the contract fields are cleared in the same statement.
    _update(deal, "deal_type_id = %s, deal_type_key = 'retail_listing', contract_price = NULL, "
                  "contract_sent_on = NULL, listed_at = 200, listing_agreement_sent_on = DATE '2026-12-02'", [listing])()
    deal.refresh_from_db()
    assert (deal.deal_type_key, deal.contract_price, deal.listed_at) == ("retail_listing", None, Decimal("200.00"))


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("leftover", ["listed_at = 100", "listing_agreement_sent_on = DATE '2026-12-01'"])
def test_retail_listing_to_contract_needs_the_listing_fields_cleared(s, leftover):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "retail_listing"))
    _update(deal, leftover)()
    cash = dtype(s["a"], "cash").pk
    refused(CHECK, "deals_deal_fields_by_type",
            _update(deal, "deal_type_id = %s, deal_type_key = 'cash', contract_price = 150", [cash]))
    _update(deal, "deal_type_id = %s, deal_type_key = 'cash', listed_at = NULL, listing_agreement_sent_on = NULL, "
                  "contract_price = 150, contract_sent_on = DATE '2026-12-02'", [cash])()
    deal.refresh_from_db()
    assert (deal.deal_type_key, deal.listed_at, deal.contract_price) == ("cash", None, Decimal("150.00"))


@pytest.mark.pg
@pytest.mark.django_db
def test_an_open_deal_can_be_edited_and_cancelled(s):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    _update(deal, "contract_price = 100, version = version + 1")()
    _update(deal, "deal_type_id = %s, deal_type_key = 'novation'", [dtype(s["a"], "novation").pk])()
    # clock_timestamp(), not now(): now() is the transaction's start, earlier than this deal's opened_at.
    _update(deal, "status = 'cancelled', cancelled_at = clock_timestamp()")()
    deal.refresh_from_db()
    assert (deal.status, deal.deal_type_key, deal.contract_price) == ("cancelled", "novation", Decimal("100.00"))


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("terminal", ["cancelled", "closed"])
@pytest.mark.parametrize("assignment", [
    "status = 'open', cancelled_at = NULL, closed_at = NULL",
    "cancelled_at = cancelled_at + interval '1 second', closed_at = closed_at + interval '1 second'",
])
def test_a_terminal_deal_keeps_its_status_and_closing_time(s, terminal, assignment):
    now = timezone.now()
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"), status=terminal,
                               opened_at=now, **{f"{terminal}_at": now})
    cause = refused(TRIGGER, None, _update(deal, assignment))
    assert "keeps its status" in str(cause)
    # Its figures stay editable.
    _update(deal, "projected_fee = 5")()


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("terminal", ["cancelled", "closed"])
def test_a_terminal_deal_may_change_its_type(s, terminal):
    """D2.3b-1 (deals.0002): LEO lets the deal type change after cancel or close."""
    now = timezone.now()
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"), status=terminal,
                               opened_at=now, **{f"{terminal}_at": now})
    _update(deal, "deal_type_id = %s, deal_type_key = 'novation', buyer_price = 7, revenue = 8,"
                  " under_contract_on = '2026-01-02'", [dtype(s["a"], "novation").pk])()
    deal.refresh_from_db()
    assert (deal.status, deal.deal_type_key, deal.buyer_price, deal.revenue) == (
        terminal, "novation", Decimal("7.00"), Decimal("8.00"))
    # The composite FK still ties the key to the type row.
    refused(FOREIGN_KEY, "deals_deal_company_type_key_fk",
            _update(deal, "deal_type_key = 'cash'"))


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("column", ["buyer_price", "revenue"])
def test_buyer_price_and_revenue_are_never_negative(s, column):
    deal = Deal.objects.create(lead=s["lead"], deal_type=dtype(s["a"], "cash"))
    refused(CHECK, f"deals_deal_{column}_non_negative", _update(deal, f"{column} = -1"))


# --- two open deals for one lead at once ----------------------------------------------------

@pytest.fixture
def harness(transactional_db, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("holder_commits", [True, False])
def test_concurrent_open_inserts_for_one_lead(harness, holder_commits):
    a = make_company("alpha")
    lead, cash, novation = make_lead(a), dtype(a, "cash"), dtype(a, "novation")
    gate = harness.gate()

    class RolledBack(Exception):
        pass

    def holder_call():
        with transaction.atomic():
            raw_deal(a, lead, cash)()
            gate.pause()
            if not holder_commits:
                raise RolledBack

    holder = harness.start("holder", holder_call)
    harness.wait_reached(gate, holder)
    waiter = harness.start("waiter", raw_deal(a, lead, novation))
    harness.wait_blocked(waiter, holder)
    assert "deals_deal" in harness.waiting_query(waiter)
    gate.open()
    if holder_commits:
        holder.result()
        error = waiter.failure()
        assert isinstance(error, IntegrityError) and sqlstate(error) == UNIQUE
        assert error.__cause__.diag.constraint_name == "deals_deal_one_open_per_lead"
        assert list(Deal.objects.values_list("deal_type_key", flat=True)) == ["cash"]
    else:
        assert isinstance(holder.failure(), RolledBack)
        waiter.result()
        assert list(Deal.objects.values_list("deal_type_key", flat=True)) == ["novation"]
    for worker in harness.workers:
        assert worker.done.wait(15)
    evidence(f"two open inserts for one lead (holder {'commits' if holder_commits else 'rolls back'}): exactly one open deal")


# --- deals.0001 reverse ---------------------------------------------------------------------

def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_deals_0001_reverses_and_reapplies_while_empty():
    assert not connection.in_atomic_block
    make_company("alpha")
    baseline = fingerprint()
    # D2.2c-2 Phase 2: leads.0005 (gate records) depends on deals.0001, so it reverses first.
    # D2.3b-1: leads.0006 (Offer %) follows leads.0005 and deals.0002 (deal editing) follows deals.0001.
    dropped_tables = {"deals_deal", "leads_leadgaterecord", "deals_expense"}  # + D2.3b-2
    dropped_keys = {"leads_note_company_lead_id_unique", "leads_history_company_lead_id_unique"}
    dropped_columns = {("leads_lead", "offer_pct")}
    others = [t for t in table_names() if t not in dropped_tables]
    assert planned(("deals", None)) == [
        ("leads.0006_lead_offer_pct", True), ("leads.0005_leadgaterecord", True),
        ("deals.0003_expense", True), ("deals.0002_deal_editing", True), ("deals.0001_initial", True),
    ]
    try:
        output = guarded_migrate("deals", "zero")
        for name in ("leads.0006_lead_offer_pct", "leads.0005_leadgaterecord", "deals.0003_expense",
                     "deals.0002_deal_editing", "deals.0001_initial"):
            assert f"Unapplying {name}" in output
        assert table_names() == others
        assert rows("SELECT count(*) FROM pg_proc WHERE proname IN ('deals_deal_guard', 'deals_expense_guard')") == [(0,)]
        assert shape(fingerprint()) == {
            k: [i for i in v if i[0] not in dropped_tables and i[1] not in dropped_keys
                and tuple(i[:2]) not in dropped_columns]
            for k, v in shape(baseline).items()
        }
        assert applied("deals") == []
        assert applied("deal_settings") == [
            "0001_initial", "0002_dealtype", "0003_option_identity_keys", "0004_handoffdefaults",  # 0004: H5
        ]
        assert "0005_leadgaterecord" not in applied("leads") and "0004_lead_board_live_idx" in applied("leads")
        assert "0006_lead_offer_pct" not in applied("leads")
    finally:
        output = guarded_migrate()
    for name in ("deals.0001_initial", "deals.0002_deal_editing", "deals.0003_expense", "leads.0005_leadgaterecord",
                 "leads.0006_lead_offer_pct"):
        assert f"Applying {name}" in output
    assert fingerprint() == baseline and pending_forward() == []


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_deals_0001_reverse_is_refused_while_a_deal_exists():
    a = make_company("alpha")
    # No expense and no D2.3b-1 values, so deals.0003, deals.0002 (and leads.0006) reverse first and deals.0001
    # refuses.
    deal = Deal.objects.create(lead=make_lead(a), deal_type=dtype(a, "cash"))
    before = fingerprint()
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("deals", "zero")
        assert "deals.0001" in str(refusal.value) and "1 deal(s) exist" in str(refusal.value)
        assert applied("deals") == ["0001_initial"]
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert list(Deal.objects.values_list("pk", flat=True)) == [deal.pk]


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_deals_0002_reverse_is_refused_while_a_deal_holds_its_values():
    a = make_company("alpha")
    deal = Deal.objects.create(lead=make_lead(a), deal_type=dtype(a, "cash"), revenue=Decimal("1"))
    before = fingerprint()
    # D2.3b-2: deals.0003 (no expense) reverses first, then deals.0002 refuses.
    assert planned(("deals", "0001_initial")) == [("deals.0003_expense", True), ("deals.0002_deal_editing", True)]
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("deals", "0001")
        assert "deals.0002" in str(refusal.value) and "1 deal(s)" in str(refusal.value)
        assert applied("deals") == ["0001_initial", "0002_deal_editing"]
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert Deal.objects.get(pk=deal.pk).revenue == Decimal("1.00")


@pytest.mark.pg
@pytest.mark.django_db(transaction=True)
def test_leads_0006_reverse_is_refused_while_a_lead_holds_an_offer_pct():
    a = make_company("alpha")
    lead = make_lead(a)
    Lead.objects.filter(pk=lead.pk).update(offer_pct=Decimal("65.125"))
    before = fingerprint()
    assert planned(("leads", "0005_leadgaterecord")) == [("leads.0006_lead_offer_pct", True)]
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "0005")
        assert "leads.0006" in str(refusal.value) and "1 lead(s)" in str(refusal.value)
        assert "0006_lead_offer_pct" in applied("leads")
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert Lead.objects.get(pk=lead.pk).offer_pct == Decimal("65.125")


def shape(fp):
    return {k: fp[k] for k in ("columns", "constraints", "indexes", "triggers")}
