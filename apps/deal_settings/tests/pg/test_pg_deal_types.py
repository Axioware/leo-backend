"""
Stage D2.2c-2 Phase 1 on PostgreSQL: what the DATABASE refuses for deal types, independently of
the models, and how seeding serialises.

Rows are written with ``bulk_create`` or raw SQL (which skip the ORM deletion guard), so a refusal
here comes from a unique / check constraint, the ``deal_settings_dealtype_guard`` trigger (no
DELETE; no change of ``company_id``, ``key`` or ``is_builtin``), or the deals' key-carrying
composite foreign key. Each statement runs in a savepoint; everything rolls
back. Written in D2.2c-2 Phase 1; NOT run until a PostgreSQL run is separately approved.
"""

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.access.tests.pg.concurrency import Harness, evidence
from apps.access.tests.pg.pg_schema import rows
from apps.accounts.models import Company
from apps.common import retry
from apps.deal_settings.defaults import DEAL_TYPES, ensure_default_deal_types
from apps.deal_settings.models import DealType
from apps.deals.models import Deal
from apps.leads.models import Lead
from apps.members.tests.pg.support import hold
from apps.pipelines.defaults import ensure_default_boards
from apps.pipelines.models import Stage

FOREIGN_KEY, UNIQUE, CHECK, TRIGGER = "23503", "23505", "23514", "23000"


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause
    return cause


def execute(statement, params=None):
    def run():
        with connection.cursor() as cur:
            cur.execute(statement, params)
    return run


def raw_type(company, key="custom", label="Custom", **fields):
    now = timezone.now()
    values = dict(company=company, key=key, label=label, created_at=now, updated_at=now)
    values.update(fields)
    return lambda: DealType.objects.bulk_create([DealType(**values)])


@pytest.fixture
def company():
    c = Company.objects.create(name="Alpha", slug="alpha")
    ensure_default_deal_types(c)
    return c


# --- structure ------------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_unique_keys_and_checks_exist():
    found = dict(rows(
        "SELECT k.conname, pg_get_constraintdef(k.oid) FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
        "WHERE c.relname = 'deal_settings_dealtype' AND k.contype IN ('u', 'c')"
    ))
    assert found["deal_settings_dealtype_key_unique"] == "UNIQUE (company_id, key)"
    assert found["deal_settings_dealtype_company_id_unique"] == "UNIQUE (company_id, id)"
    assert found["deal_settings_dealtype_id_key_unique"] == "UNIQUE (company_id, id, key)"
    assert "removed_at IS NULL" in found["deal_settings_dealtype_builtin_not_removed"]
    assert {"deal_settings_dealtype_key_present", "deal_settings_dealtype_label_trimmed"} <= set(found)


@pytest.mark.pg
@pytest.mark.django_db
def test_the_guard_trigger_exists():
    assert rows(
        "SELECT t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relname = 'deal_settings_dealtype' AND NOT t.tgisinternal"
    ) == [(
        "deal_settings_dealtype_guard_trg",
        "CREATE TRIGGER deal_settings_dealtype_guard_trg BEFORE DELETE OR UPDATE ON public.deal_settings_dealtype "
        "FOR EACH ROW EXECUTE FUNCTION deal_settings_dealtype_guard()",
        "O",
    )]


# --- refusals -------------------------------------------------------------------------------

@pytest.mark.pg
@pytest.mark.django_db
def test_keys_are_unique_per_company(company):
    refused(UNIQUE, "deal_settings_dealtype_key_unique", raw_type(company, key="cash"))
    other = Company.objects.create(name="Beta", slug="beta")
    raw_type(other, key="cash")()  # another company may reuse it


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("fields, constraint", [
    ({"key": ""}, "deal_settings_dealtype_key_present"),
    ({"label": " Cash "}, "deal_settings_dealtype_label_trimmed"),
    ({"label": ""}, "deal_settings_dealtype_label_trimmed"),
    ({"is_builtin": True, "removed_at": timezone.now()}, "deal_settings_dealtype_builtin_not_removed"),
])
def test_checks(company, fields, constraint):
    refused(CHECK, constraint, raw_type(company, **fields))


@pytest.mark.pg
@pytest.mark.django_db
def test_a_builtin_type_cannot_be_soft_removed_but_a_custom_one_can(company):
    refused(CHECK, "deal_settings_dealtype_builtin_not_removed", execute(
        "UPDATE deal_settings_dealtype SET removed_at = now() WHERE company_id = %s AND key = 'cash'", [company.pk]))
    raw_type(company, key="pending", label="Pending")()
    execute("UPDATE deal_settings_dealtype SET removed_at = now() WHERE company_id = %s AND key = 'pending'", [company.pk])()


@pytest.mark.pg
@pytest.mark.django_db
def test_no_deal_type_row_is_ever_deleted(company):
    raw_type(company, key="pending", label="Pending")()
    for key in ("cash", "pending"):
        cause = refused(TRIGGER, None, execute(
            "DELETE FROM deal_settings_dealtype WHERE company_id = %s AND key = %s", [company.pk, key]))
        assert "never deleted" in str(cause)
    assert DealType.objects.filter(company=company).count() == len(DEAL_TYPES) + 1


def _set(company, key, assignment, params=()):
    return execute(
        f"UPDATE deal_settings_dealtype SET {assignment} WHERE company_id = %s AND key = %s", [*params, company.pk, key])


def identity_refused(call):
    cause = refused(TRIGGER, None, call)
    assert "company, key and built-in flag never change" in str(cause)


@pytest.mark.pg
@pytest.mark.django_db
@pytest.mark.parametrize("key", ["jv", "pending"])  # an unreferenced built-in and an unreferenced custom type
def test_a_types_key_never_changes_even_unreferenced(company, key):
    raw_type(company, key="pending", label="Pending")()
    identity_refused(_set(company, key, "key = 'renamed'"))
    assert DealType.objects.filter(company=company, key=key).exists()


@pytest.mark.pg
@pytest.mark.django_db
def test_builtin_and_custom_never_swap(company):
    raw_type(company, key="pending", label="Pending")()
    identity_refused(_set(company, "cash", "is_builtin = false"))
    identity_refused(_set(company, "pending", "is_builtin = true"))
    # Flipping and removing in one statement is refused too (the trigger runs before the check).
    identity_refused(_set(company, "cash", "is_builtin = false, removed_at = now()"))


@pytest.mark.pg
@pytest.mark.django_db
def test_a_type_never_moves_to_another_company(company):
    other = Company.objects.create(name="Beta", slug="beta")
    raw_type(company, key="pending", label="Pending")()
    for key in ("cash", "pending"):
        identity_refused(_set(company, key, "company_id = %s", [other.pk]))


@pytest.mark.pg
@pytest.mark.django_db
def test_label_position_enabled_and_custom_removal_stay_editable(company):
    raw_type(company, key="pending", label="Pending")()
    _set(company, "cash", "label = 'Cash Deal', position = 40, is_enabled = false")()
    _set(company, "pending", "removed_at = now(), label = 'Pending (old)'")()
    # A no-op write of the identity columns is not a change.
    _set(company, "jv", "key = key, is_builtin = is_builtin, company_id = company_id")()
    cash = DealType.objects.get(company=company, key="cash")
    assert (cash.label, cash.position, cash.is_enabled, cash.is_builtin) == ("Cash Deal", 40, False, True)
    assert DealType.objects.get(company=company, key="pending").removed_at is not None


@pytest.mark.pg
@pytest.mark.django_db
def test_the_key_foreign_key_also_holds_a_referenced_key_with_the_trigger_off(company):
    """
    Defence in depth: with the guard trigger disabled inside this test's own transaction (rolled
    back afterwards), the deals' composite foreign key still refuses renaming a referenced key.
    """
    ensure_default_boards(company)
    st = Stage.objects.select_related("board").get(company=company, board__key="active_leads", key="new_leads")
    lead = Lead.objects.create(company=company, number=1, board=st.board, stage=st, stage_entered_at=timezone.now())
    Deal.objects.create(lead=lead, deal_type=DealType.objects.get(company=company, key="cash"))
    identity_refused(_set(company, "cash", "key = 'cash_deal'"))
    # The fixture's inserts leave deferred foreign-key checks queued on deal_settings_dealtype, and
    # PostgreSQL refuses ALTER TABLE on a table with pending trigger events (SQLSTATE 55006). Fire
    # them now (same transaction; the rows are valid), so the queue is empty before the ALTER.
    execute("SET CONSTRAINTS ALL IMMEDIATE")()
    execute('ALTER TABLE "deal_settings_dealtype" DISABLE TRIGGER "deal_settings_dealtype_guard_trg"')()
    try:
        refused(FOREIGN_KEY, "deals_deal_company_type_key_fk", _set(company, "cash", "key = 'cash_deal'"))
    finally:
        execute('ALTER TABLE "deal_settings_dealtype" ENABLE TRIGGER "deal_settings_dealtype_guard_trg"')()
    assert rows(
        "SELECT t.tgenabled::text FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE c.relname = 'deal_settings_dealtype' AND t.tgname = 'deal_settings_dealtype_guard_trg'"
    ) == [("O",)]


# --- seeding under overlap ------------------------------------------------------------------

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
def test_concurrent_seeding_waits_on_the_company_row_and_adds_nothing_twice(harness):
    c = Company.objects.create(name="Alpha", slug="alpha")
    holder, gate = hold(harness, "holder", lambda: ensure_default_deal_types(c.pk))
    waiter = harness.start("waiter", lambda: ensure_default_deal_types(c.pk))
    harness.wait_blocked(waiter, holder)
    assert "accounts_company" in harness.waiting_query(waiter)
    gate.open()
    assert len(holder.result()) == len(DEAL_TYPES)
    assert waiter.result() == []
    for worker in harness.workers:
        assert worker.done.wait(15)
    assert DealType.objects.filter(company=c).count() == len(DEAL_TYPES)
    evidence("two seeders at once: the second waited on the company row and found nothing missing")
