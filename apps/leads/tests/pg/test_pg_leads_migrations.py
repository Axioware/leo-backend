"""
Stage L1a on PostgreSQL: leads.0001 reverses and reapplies cleanly while it has no append-only
rows, and refuses to reverse (changing nothing) once activity or stage history exists. Transactional
test mode; every migrate is target-verified by ``guarded_migrate``.

L1b-4a.1 added leads.0003 (contact roles, side, label): a rollback below 0003 first reverses it (its
own guard passes here: only seller links, no side or label), so these tests leave those two columns
out of their snapshots. leads.0003 / contacts.0002 have their own tests (``test_pg_contact_migrations``).

D2.2c-2 Phase 1 added deals.0001 (depends on leads.0001): reversing leads to zero reverses it just
before leads.0001. It refuses while any deal exists (``test_reverse_stops_at_deals_0001_while_a_deal_exists``);
with no deal it drops ``deals_deal``, so these snapshots leave that table out.
"""

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError

from apps.access.tests.pg.pg_schema import data_snapshot, fingerprint, guarded_migrate, pending_forward, planned, rows, table_names
from apps.leads.models import Lead

from ..conftest import post_lead

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

LEADS_TABLES = {
    "leads_lead", "leads_property", "leads_propertylien", "leads_leadcontact", "leads_leadproperty",
    "leads_leadseat", "leads_leadstagehistory", "leads_leadevent", "leads_leadnote", "leads_tag",
    "leads_leadtag", "leads_leadattribution", "leads_leadcounter", "leads_leadgaterecord",
}
DEALS_TABLES = {"deals_deal", "deals_expense"}  # D2.2c-2 Phase 1: deals.0001 depends on leads.0001; + D2.3b-2
EXPENSE_TABLES = {"deals_expense"}  # D2.3b-2: deals.0003, reversed before deals.0002
GATE_TABLES = {"leads_leadgaterecord"}  # D2.2c-2 Phase 2: leads.0005, the first to reverse


def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


def test_dependencies_are_minimal():
    from django.db.migrations.loader import MigrationLoader

    disk = MigrationLoader(connection).disk_migrations
    base = ("accounts", "0003_companymembership_access_level_jobrole_and_more")
    for app in ("pipelines", "sources", "contacts"):
        assert disk[(app, "0001_initial")].dependencies == [base], app
    deps = set(disk[("leads", "0001_initial")].dependencies)
    assert {base, ("contacts", "0001_initial"), ("pipelines", "0001_initial"), ("sources", "0001_initial")} <= deps
    assert disk[("leads", "0002_lead_created_by")].dependencies == [("leads", "0001_initial")]
    assert disk[("leads", "0003_leadcontact_roles_side_label")].dependencies == [("leads", "0002_lead_created_by")]
    assert disk[("leads", "0004_lead_board_live_idx")].dependencies == [("leads", "0003_leadcontact_roles_side_label")]
    assert disk[("contacts", "0002_contact_version_and_naming_rule")].dependencies == [("contacts", "0001_initial")]
    # D2.2c-2 Phase 2: gate records need the board index migration, deals and the option identity keys.
    gate_deps = set(disk[("leads", "0005_leadgaterecord")].dependencies)
    assert {("leads", "0004_lead_board_live_idx"), ("deals", "0001_initial"),
            ("deal_settings", "0003_option_identity_keys")} <= gate_deps
    assert {d[0] for d in gate_deps} == {"leads", "deals", "deal_settings", "accounts"}  # + the user model only


def test_reverse_and_reapply_while_empty(crm):
    assert not connection.in_atomic_block
    assert set(table_names()) >= LEADS_TABLES
    baseline = fingerprint()
    others = [t for t in table_names() if t not in LEADS_TABLES | DEALS_TABLES]
    where = {"django_migrations": "t.app NOT IN ('leads', 'deals')"}
    records = data_snapshot(others, where=where)
    assert planned(("leads", None)) == [
        ("leads.0006_lead_offer_pct", True),  # D2.3b-1
        ("leads.0005_leadgaterecord", True), ("leads.0004_lead_board_live_idx", True),
        ("leads.0003_leadcontact_roles_side_label", True),
        ("leads.0002_lead_created_by", True), ("deals.0003_expense", True),  # D2.3b-2
        ("deals.0002_deal_editing", True),  # D2.3b-1
        ("deals.0001_initial", True), ("leads.0001_initial", True),
    ]
    try:
        output = guarded_migrate("leads", "zero")
        assert "Unapplying leads.0006_lead_offer_pct" in output and "Unapplying deals.0002_deal_editing" in output
        assert "Unapplying deals.0003_expense" in output
        assert "Unapplying leads.0005_leadgaterecord" in output
        assert "Unapplying leads.0004_lead_board_live_idx" in output
        assert "Unapplying leads.0003_leadcontact_roles_side_label" in output
        assert "Unapplying leads.0002_lead_created_by" in output and "Unapplying leads.0001_initial" in output
        assert "Unapplying deals.0001_initial" in output
        assert table_names() == sorted(others)
        assert rows("SELECT count(*) FROM pg_proc WHERE proname IN ('leads_append_only', 'deals_deal_guard', 'deals_expense_guard')") == [(0,)]
        assert data_snapshot(others, where=where) == records  # boards, vendors, contacts untouched
        assert applied("leads") == [] and applied("deals") == []
    finally:
        output = guarded_migrate()
    assert "Applying leads.0001_initial" in output and "Applying leads.0002_lead_created_by" in output
    assert "Applying leads.0003_leadcontact_roles_side_label" in output
    assert "Applying leads.0004_lead_board_live_idx" in output and "Applying deals.0001_initial" in output
    assert "Applying leads.0005_leadgaterecord" in output
    assert "Applying leads.0006_lead_offer_pct" in output and "Applying deals.0002_deal_editing" in output
    assert "Applying deals.0003_expense" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(others, where=where) == records


def test_reverse_is_refused_once_activity_exists(crm):
    """
    A system-created lead records no creator and no Offer %, so 0006, 0005 (no gate record), 0004 (index only), 0003
    and 0002 reverse (Django commits each migration on its own), and so do deals.0003, deals.0002 and deals.0001 (no deal
    exists); then leads.0001's
    guard refuses, keeping every lead table and row. Reapplying restores the exact schema.
    """
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]),
                         services.NewLead(first_name="Intake", phone="(312) 555-0142"))
    before = fingerprint()
    keep = {"django_migrations": "NOT (t.app = 'deals' OR (t.app = 'leads' AND t.name IN ('0002_lead_created_by', '0003_leadcontact_roles_side_label', '0004_lead_board_live_idx', '0005_leadgaterecord', '0006_lead_offer_pct')))"}
    dropped = {"leads_lead": ["created_by_id", "offer_pct"], "leads_leadcontact": ["side", "label"]}
    kept = [t for t in table_names() if t not in DEALS_TABLES | GATE_TABLES]
    records = data_snapshot(kept, where=keep, without_columns=dropped)
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "zero")
        assert "leads.0001" in str(refusal.value) and "append-only rows exist" in str(refusal.value)
        assert applied("leads") == ["0001_initial"] and applied("deals") == []
        assert set(table_names()) >= LEADS_TABLES - GATE_TABLES and not set(table_names()) & (DEALS_TABLES | GATE_TABLES)
        assert data_snapshot(kept, where=keep, without_columns=dropped) == records
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert applied("leads") == [
        "0001_initial", "0002_lead_created_by", "0003_leadcontact_roles_side_label", "0004_lead_board_live_idx",
        "0005_leadgaterecord", "0006_lead_offer_pct",
    ]
    assert Lead.objects.count() == 1


def test_0002_reverses_and_reapplies_while_no_creator_is_recorded(crm):
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]), services.NewLead(first_name="Intake"))
    baseline = fingerprint()
    others = [t for t in table_names() if t not in {"leads_lead", "leads_leadcontact"} | GATE_TABLES]
    where = {"django_migrations": "NOT (t.app = 'leads' AND t.name IN ('0002_lead_created_by', '0003_leadcontact_roles_side_label', '0004_lead_board_live_idx', '0005_leadgaterecord', '0006_lead_offer_pct'))"}
    records = data_snapshot(others, where=where)
    narrowed = {"leads_lead": ["created_by_id", "offer_pct"], "leads_leadcontact": ["side", "label"]}
    leads = data_snapshot(["leads_lead", "leads_leadcontact"], without_columns=narrowed)
    try:
        output = guarded_migrate("leads", "0001")
        assert "Unapplying leads.0006_lead_offer_pct" in output  # D2.3b-1
        assert "Unapplying leads.0005_leadgaterecord" in output
        assert "Unapplying leads.0004_lead_board_live_idx" in output
        assert "Unapplying leads.0003_leadcontact_roles_side_label" in output
        assert "Unapplying leads.0002_lead_created_by" in output
        columns = [c[1] for c in fingerprint()["columns"] if c[0] == "leads_lead"]
        assert "created_by_id" not in columns
        assert rows("SELECT count(*) FROM pg_constraint WHERE conname = 'leads_lead_company_created_by_fk'") == [(0,)]
        assert data_snapshot(others, where=where) == records
        assert applied("leads") == ["0001_initial"]
    finally:
        output = guarded_migrate()
    assert "Applying leads.0002_lead_created_by" in output and "Applying leads.0003_leadcontact_roles_side_label" in output
    assert "Applying leads.0004_lead_board_live_idx" in output and "Applying leads.0005_leadgaterecord" in output
    assert "Applying leads.0006_lead_offer_pct" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(["leads_lead", "leads_leadcontact"], without_columns=narrowed) == leads


def test_0002_reverse_is_refused_while_a_creator_is_recorded(crm):
    from apps.leads.models import LeadEvent, LeadStageHistory

    assert post_lead(crm, "user", assign_to=str(crm["user"].pk)).status_code == 201
    # Only 0002's own guard is under test: the append-only rows would also stop 0001 later.
    assert LeadEvent.objects.exists() and LeadStageHistory.objects.exists()
    baseline = fingerprint()
    try:
        guarded_migrate("leads", "0002")  # 0005 (no gate record), 0004 (index) and 0003 reverse first (seller link only, no side / label)
        before = fingerprint()
        records = data_snapshot(table_names())
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "0001")
        assert "leads.0002" in str(refusal.value) and "1 lead(s) record their creator" in str(refusal.value)
        assert fingerprint() == before and data_snapshot(table_names()) == records
        assert applied("leads") == ["0001_initial", "0002_lead_created_by"]
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []


def test_reverse_stops_at_deals_0001_while_a_deal_exists(crm):
    """
    D2.2c-2 Phase 1: with a deal recorded, leads.0006, 0005, 0004, 0003 and 0002 reverse, and so does
    deals.0003 (D2.3b-2: no expense) and deals.0002 (D2.3b-1: the deal holds none of its values and no lead
    holds an Offer %); then deals.0001's
    guard refuses before dropping anything: the deal, every lead table and leads.0001 stay. Reapplying
    restores the exact schema.
    """
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.deal_settings.defaults import ensure_default_deal_types
    from apps.deal_settings.models import DealType
    from apps.deals.models import Deal
    from apps.leads import services

    created = services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]),
                                   services.NewLead(first_name="Intake", phone="(312) 555-0142"))
    ensure_default_deal_types(crm["c1"])
    deal = Deal.objects.create(lead=created.lead, deal_type=DealType.objects.get(company=crm["c1"], key="cash"))
    before = fingerprint()
    keep = {"django_migrations": "NOT ((t.app = 'leads' AND t.name IN ('0002_lead_created_by', '0003_leadcontact_roles_side_label', '0004_lead_board_live_idx', '0005_leadgaterecord', '0006_lead_offer_pct')) OR (t.app = 'deals' AND t.name IN ('0002_deal_editing', '0003_expense')))"}
    dropped = {"leads_lead": ["created_by_id", "offer_pct"], "leads_leadcontact": ["side", "label"],
               "deals_deal": ["buyer_price", "revenue", "under_contract_on"]}  # D2.3b-1
    kept = [t for t in table_names() if t not in GATE_TABLES | EXPENSE_TABLES]
    records = data_snapshot(kept, where=keep, without_columns=dropped)
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "zero")
        assert "deals.0001" in str(refusal.value) and "1 deal(s) exist" in str(refusal.value)
        assert applied("leads") == ["0001_initial"] and applied("deals") == ["0001_initial"]
        assert set(table_names()) >= (LEADS_TABLES - GATE_TABLES) | (DEALS_TABLES - EXPENSE_TABLES)
        assert not set(table_names()) & (GATE_TABLES | EXPENSE_TABLES)
        assert data_snapshot(kept, where=keep, without_columns=dropped) == records
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert list(Deal.objects.values_list("pk", flat=True)) == [deal.pk]


def test_reverse_stops_at_leads_0005_while_a_gate_record_exists(crm):
    """
    D2.2c-2 Phase 2: a lead moved to Cold Leads through its form leaves a gate record, so leads.0005's
    guard (the last forward operation, the first in reverse) refuses before anything is dropped: the
    record, its table, the two identity keys it rests on and every lead row stay, and leads.0005 stays
    applied. Reapplying is a no-op that restores the exact schema.
    """
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.deal_settings.defaults import ensure_default_move_options
    from apps.deal_settings.models import MoveReason
    from apps.leads import editing, services
    from apps.leads.models import LeadGateRecord
    from apps.pipelines.models import Stage

    admin = crm["admin"]
    ensure_default_move_options(crm["c1"])
    lead = services.create_lead(Actor.api(admin), admin.company_id, get_effective(admin),
                                services.NewLead(first_name="Pat")).lead
    cold = Stage.objects.get(company=crm["c1"], board__key="cold_leads", key="unresponsive")
    reason = MoveReason.objects.get(company=crm["c1"], kind="cold", key="low_equity")
    editing.move_lead(Actor.api(admin), admin.company_id, get_effective(admin), lead.pk, 1, cold.board_id, cold.pk,
                      "", form={"gate": "cold", "reason": str(reason.pk)})
    record = LeadGateRecord.objects.get(lead=lead)
    before = fingerprint()
    # D2.3b-1: leads.0006 (no Offer % recorded) reverses first and is committed on its own; 0005 then refuses.
    no_offer_pct = {"leads_lead": ["offer_pct"]}
    not_0006 = {"django_migrations": "NOT (t.app = 'leads' AND t.name = '0006_lead_offer_pct')"}
    records = data_snapshot(table_names(), without_columns=no_offer_pct, where=not_0006)
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "0004")
        assert "leads.0005" in str(refusal.value) and "1 gate record(s) exist" in str(refusal.value)
        assert {k: [i for i in v if tuple(i[:2]) != ("leads_lead", "offer_pct")] for k, v in before.items()} == fingerprint()
        assert data_snapshot(table_names(), without_columns=no_offer_pct, where=not_0006) == records
        assert applied("leads")[-1] == "0005_leadgaterecord"
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert list(LeadGateRecord.objects.values_list("pk", flat=True)) == [record.pk]
