"""
Stage L1a on PostgreSQL: leads.0001 reverses and reapplies cleanly while it has no append-only
rows, and refuses to reverse (changing nothing) once activity or stage history exists. Transactional
test mode; every migrate is target-verified by ``guarded_migrate``.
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


def test_reverse_and_reapply_while_empty(crm):
    assert not connection.in_atomic_block
    assert set(table_names()) >= LEADS_TABLES
    baseline = fingerprint()
    others = [t for t in table_names() if t not in LEADS_TABLES]
    where = {"django_migrations": "t.app <> 'leads'"}
    records = data_snapshot(others, where=where)
    assert planned(("leads", None)) == [("leads.0002_lead_created_by", True), ("leads.0001_initial", True)]
    try:
        output = guarded_migrate("leads", "zero")
        assert "Unapplying leads.0002_lead_created_by" in output and "Unapplying leads.0001_initial" in output
        assert table_names() == sorted(others)
        assert rows("SELECT count(*) FROM pg_proc WHERE proname = 'leads_append_only'") == [(0,)]
        assert data_snapshot(others, where=where) == records  # boards, vendors, contacts untouched
        assert applied("leads") == []
    finally:
        output = guarded_migrate()
    assert "Applying leads.0001_initial" in output and "Applying leads.0002_lead_created_by" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(others, where=where) == records


def test_reverse_is_refused_once_activity_exists(crm):
    """
    A system-created lead records no creator, so 0002 reverses (Django commits each migration on
    its own); then leads.0001's guard refuses, keeping every lead table and row. Reapplying 0002
    restores the exact schema.
    """
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]),
                         services.NewLead(first_name="Intake", phone="(312) 555-0142"))
    before = fingerprint()
    keep = {"django_migrations": "NOT (t.app = 'leads' AND t.name = '0002_lead_created_by')"}
    records = data_snapshot(table_names(), where=keep, without_columns={"leads_lead": ["created_by_id"]})
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "zero")
        assert "leads.0001" in str(refusal.value) and "append-only rows exist" in str(refusal.value)
        assert applied("leads") == ["0001_initial"]
        assert set(table_names()) >= LEADS_TABLES
        assert data_snapshot(table_names(), where=keep, without_columns={"leads_lead": ["created_by_id"]}) == records
    finally:
        guarded_migrate()
    assert fingerprint() == before and pending_forward() == []
    assert applied("leads") == ["0001_initial", "0002_lead_created_by"]
    assert Lead.objects.count() == 1


def test_0002_reverses_and_reapplies_while_no_creator_is_recorded(crm):
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.leads import services

    services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]), services.NewLead(first_name="Intake"))
    baseline = fingerprint()
    others = [t for t in table_names() if t != "leads_lead"]
    where = {"django_migrations": "NOT (t.app = 'leads' AND t.name = '0002_lead_created_by')"}
    records = data_snapshot(others, where=where)
    leads = data_snapshot(["leads_lead"], without_columns={"leads_lead": ["created_by_id"]})
    try:
        output = guarded_migrate("leads", "0001")
        assert "Unapplying leads.0002_lead_created_by" in output
        columns = [c[1] for c in fingerprint()["columns"] if c[0] == "leads_lead"]
        assert "created_by_id" not in columns
        assert rows("SELECT count(*) FROM pg_constraint WHERE conname = 'leads_lead_company_created_by_fk'") == [(0,)]
        assert data_snapshot(others, where=where) == records
        assert applied("leads") == ["0001_initial"]
    finally:
        output = guarded_migrate()
    assert "Applying leads.0002_lead_created_by" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(["leads_lead"], without_columns={"leads_lead": ["created_by_id"]}) == leads


def test_0002_reverse_is_refused_while_a_creator_is_recorded(crm):
    from apps.leads.models import LeadEvent, LeadStageHistory

    assert post_lead(crm, "user", assign_to=str(crm["user"].pk)).status_code == 201
    # Only 0002's own guard is under test: the append-only rows would also stop 0001 later.
    assert LeadEvent.objects.exists() and LeadStageHistory.objects.exists()
    before = fingerprint()
    records = data_snapshot(table_names())
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("leads", "0001")
    assert "leads.0002" in str(refusal.value) and "1 lead(s) record their creator" in str(refusal.value)
    assert fingerprint() == before and data_snapshot(table_names()) == records
    assert applied("leads") == ["0001_initial", "0002_lead_created_by"] and pending_forward() == []
