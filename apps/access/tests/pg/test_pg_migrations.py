"""
Stage 7.2: the migrations as applied to the PostgreSQL test database.
The first run of this module (with an empty database) applies all of them
during pytest-django's setup, behind the guards in the root conftest.
"""

from io import StringIO

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

from config.testdb import UnsafeTarget, captured_target

from .pg_schema import guarded_migrate, pending_forward, rows, table_names

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

ACCOUNTS_3 = "0003_companymembership_access_level_jobrole_and_more"
ACCESS_TABLES = ["access_accesschangelog", "access_membershippermission", "access_permission"]


def applied_order():
    return [f"{m.app}.{m.name}" for m in MigrationRecorder.Migration.objects.order_by("id")]


def test_every_migration_on_disk_is_applied_and_nothing_else():
    loader = MigrationLoader(connection)
    on_disk = {f"{a}.{n}" for a, n in loader.graph.nodes}
    assert set(applied_order()) == on_disk
    # 27 of ours + accounts.0004-0007 + authn.0001-0002 + invitations.0002 + 12 of the JWT blacklist
    # + availability.0001 (Stage 11.4) + pipelines, sources, contacts and leads 0001, leads 0002 (L1a)
    # + contacts.0002 and leads.0003 (L1b-4a.1) + leads.0004 (D2.0 board index)
    assert len(on_disk) == 55
    assert pending_forward() == []


def test_application_order_respects_the_dependencies():
    order = applied_order()
    at = order.index
    assert at("auth.0001_initial") < at("accounts.0001_initial")
    assert at("accounts.0001_initial") < at("accounts.0002_company_companymembership")
    assert at("accounts.0002_company_companymembership") < at(f"accounts.{ACCOUNTS_3}")
    assert at(f"accounts.{ACCOUNTS_3}") < at("access.0001_initial")
    assert at("accounts.0005_user_credentials_version") < at("accounts.0006_company_created_by")  # step 6
    assert at("accounts.0006_company_created_by") < at("accounts.0007_membershipjobrolechangelog")  # 11.1
    assert at("invitations.0001_initial") < at("invitations.0002_invitation_email_token_digest")  # step 8
    assert at(f"accounts.{ACCOUNTS_3}") < at("availability.0001_initial")  # 11.4
    for app in ("pipelines", "sources", "contacts"):  # L1a
        assert at(f"accounts.{ACCOUNTS_3}") < at(f"{app}.0001_initial") < at("leads.0001_initial")
    assert at("leads.0001_initial") < at("leads.0002_lead_created_by")
    assert at("contacts.0001_initial") < at("contacts.0002_contact_version_and_naming_rule")  # L1b-4a.1
    assert at("leads.0002_lead_created_by") < at("leads.0003_leadcontact_roles_side_label")  # L1b-4a.1
    assert at("leads.0003_leadcontact_roles_side_label") < at("leads.0004_lead_board_live_idx")  # D2.0


def test_access_0001_declares_exactly_its_two_dependencies():
    migration = MigrationLoader(connection).disk_migrations[("access", "0001_initial")]
    user_app = settings.AUTH_USER_MODEL.split(".")[0]
    assert sorted(migration.dependencies) == sorted(
        [("accounts", ACCOUNTS_3), (user_app, "__first__")]
    )


def test_the_tables_are_the_14_of_the_base_project_plus_access_teams_invitations_authn_blacklist_and_availability():
    names = table_names()
    # 14 + 3 access + 3 teams + 2 invitations + 2 authn + 2 blacklist + job-role log + 4 availability
    # + Stage L1a: 2 pipelines + 3 sources + 2 contacts + 13 leads
    assert len(names) == 51
    assert [t for t in names if t.startswith("access_")] == ACCESS_TABLES
    assert [t for t in names if t.startswith("availability_")] == [
        "availability_availabilitychangelog", "availability_memberavailability",
        "availability_membertimeoff", "availability_memberworkinghours",
    ]
    assert [t for t in names if t.split("_")[0] in ("pipelines", "sources", "contacts")] == [
        "contacts_contact", "contacts_contactpoint", "pipelines_board", "pipelines_stage",
        "sources_channel", "sources_source", "sources_vendor",
    ]
    assert len([t for t in names if t.startswith("leads_")]) == 13


def test_no_application_data_was_created_by_migrating():
    for model in apps.get_models(include_auto_created=True):
        if model._meta.app_label in {"accounts", "access", "teams", "invitations", "availability", "pipelines", "sources", "contacts", "leads"}:
            assert rows(f'SELECT count(*) FROM "{model._meta.db_table}"') == [(0,)], model
    assert rows(
        "SELECT count(*) FROM auth_permission WHERE codename = 'operate_company_access'"
    ) == [(1,)]


def test_migrating_again_is_a_no_op_and_state_matches_the_models():
    assert "No migrations to apply" in guarded_migrate()
    call_command("migrate", check_unapplied=True, stdout=StringIO())
    out = StringIO()
    call_command("makemigrations", check_changes=True, dry_run=True, stdout=out)
    assert "No changes detected" in out.getvalue()


def test_the_pre_migrate_guard_refuses_a_wrong_target(monkeypatch):
    """Simulate a wrong expectation: migrate must be refused before doing anything."""
    from config import testdb

    wrong = {**captured_target(), "expected_name": "somewhere_else_test"}
    monkeypatch.setattr(testdb, "_TARGET", wrong)
    before = applied_order()
    with pytest.raises(UnsafeTarget):
        call_command("migrate", interactive=False, stdout=StringIO())
    monkeypatch.undo()
    assert applied_order() == before


def test_the_connection_tripwire_refuses_other_databases_and_ports():
    import psycopg

    target = captured_target()
    for dbname, port in [(target["dev_name"], 5433), (target["expected_name"], 5432), ("template1", 5433)]:
        with pytest.raises(UnsafeTarget):
            psycopg.connect(dbname=dbname, port=port)
