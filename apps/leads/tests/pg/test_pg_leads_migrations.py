"""
Stage L1a on PostgreSQL: leads.0001 reverses and reapplies cleanly while it has no append-only
rows, and refuses to reverse (changing nothing) once activity or stage history exists. Transactional
test mode; every migrate is target-verified by ``guarded_migrate``.

L1b-4a.1 added leads.0003 (contact roles, side, label): a rollback below 0003 first reverses it (its
own guard passes here: only seller links, no side or label), so these tests leave those two columns
out of their snapshots. leads.0003 / contacts.0002 have their own tests (``test_pg_contact_migrations``).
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
    "leads_leadtag", "leads_leadattribution", "leads_leadcounter",
}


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


def test_reverse_and_reapply_while_empty(crm):
    assert not connection.in_atomic_block
    assert set(table_names()) >= LEADS_TABLES
    baseline = fingerprint()
    others = [t for t in table_names() if t not in LEADS_TABLES]
    where = {"django_migrations": "t.app <> 'leads'"}
    records = data_snapshot(others, where=where)
    assert planned(("leads", None)) == [
        ("leads.0004_lead_board_live_idx", True), ("leads.0003_leadcontact_roles_side_label", True),
        ("leads.0002_lead_created_by", True), ("leads.0001_initial", True),
    ]
    try:
        output = guarded_migrate("leads", "zero")
        assert "Unapplying leads.0004_lead_board_live_idx" in output
        assert "Unapplying leads.0003_leadcontact_roles_side_label" in output
        assert "Unapplying leads.0002_lead_created_by" in output and "Unapplying leads.0001_initial" in output
        assert table_names() == sorted(others)
        assert rows("SELECT count(*) FROM pg_proc WHERE proname = 'leads_append_only'") == [(0,)]
        assert data_snapshot(others, where=where) == records  # boards, vendors, contacts untouched
        assert applied("leads") == []
    finally:
        output = guarded_migrate()
    assert "Applying leads.0001_initial" in output and "Applying leads.0002_lead_created_by" in output
    assert "Applying leads.0003_leadcontact_roles_side_label" in output
    assert "Applying leads.0004_lead_board_live_idx" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(others, where=where) == records


def test_reverse_is_refused_once_activity_exists(crm):
    """
    A system-created lead records no creator, so 0004 (index only), 0003 and 0002 reverse (Django
    commits each migration on its own); then leads.0001's guard refuses, keeping every lead table
    and row. Reapplying 0002, 0003 and 0004 restores the exact schema.
    """
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]),
                         services.NewLead(first_name="Intake", phone="(312) 555-0142"))
    before = fingerprint()
    keep = {"django_migrations": "NOT (t.app = 'leads' AND t.name IN ('0002_lead_created_by', '0003_leadcontact_roles_side_label', '0004_lead_board_live_idx'))"}
    dropped = {"leads_lead": ["created_by_id"], "leads_leadcontact": ["side", "label"]}
    records = data_snapshot(table_names(), where=keep, without_columns=dropped)
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "zero")
        assert "leads.0001" in str(refusal.value) and "append-only rows exist" in str(refusal.value)
        assert applied("leads") == ["0001_initial"]
        assert set(table_names()) >= LEADS_TABLES
        assert data_snapshot(table_names(), where=keep, without_columns=dropped) == records
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert applied("leads") == [
        "0001_initial", "0002_lead_created_by", "0003_leadcontact_roles_side_label", "0004_lead_board_live_idx",
    ]
    assert Lead.objects.count() == 1


def test_0002_reverses_and_reapplies_while_no_creator_is_recorded(crm):
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]), services.NewLead(first_name="Intake"))
    baseline = fingerprint()
    others = [t for t in table_names() if t not in ("leads_lead", "leads_leadcontact")]
    where = {"django_migrations": "NOT (t.app = 'leads' AND t.name IN ('0002_lead_created_by', '0003_leadcontact_roles_side_label', '0004_lead_board_live_idx'))"}
    records = data_snapshot(others, where=where)
    narrowed = {"leads_lead": ["created_by_id"], "leads_leadcontact": ["side", "label"]}
    leads = data_snapshot(["leads_lead", "leads_leadcontact"], without_columns=narrowed)
    try:
        output = guarded_migrate("leads", "0001")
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
    assert "Applying leads.0004_lead_board_live_idx" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(["leads_lead", "leads_leadcontact"], without_columns=narrowed) == leads


def test_0002_reverse_is_refused_while_a_creator_is_recorded(crm):
    from apps.leads.models import LeadEvent, LeadStageHistory

    assert post_lead(crm, "user", assign_to=str(crm["user"].pk)).status_code == 201
    # Only 0002's own guard is under test: the append-only rows would also stop 0001 later.
    assert LeadEvent.objects.exists() and LeadStageHistory.objects.exists()
    baseline = fingerprint()
    try:
        guarded_migrate("leads", "0002")  # 0004 (index) and 0003 reverse first (seller link only, no side / label)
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
