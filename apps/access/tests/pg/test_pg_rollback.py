"""
Stage 7.2: reverse migrations and reapply them, in transactional test mode (never
inside the test transaction wrapper). Seed rows are committed to the test
database only; pytest-django flushes it at teardown.

  A: reverse access.0001 only.
  B: reverse access.0001 and accounts.0003 (target accounts 0002).

The exact reverse plan is asserted before anything runs, the schema is migrated
forward again in ``finally``, and nothing unrelated may change.
"""

import pytest
from django.db import connection

from django.db.migrations.exceptions import IrreversibleError

from apps.access import catalog_sync, services
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import OverrideSpec, change_access_level, set_permission_override
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole
from apps.accounts.services import assign_job_role

from .pg_schema import (
    data_snapshot, fingerprint, guarded_migrate, pending_forward, planned, rows, table_names,
)

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

ACCOUNTS_2 = "0002_company_companymembership"
ACCOUNTS_3 = "0003_companymembership_access_level_jobrole_and_more"
ACCOUNTS_4 = "0004_user_email_verified_at"
ACCOUNTS_5 = "0005_user_credentials_version"
ACCOUNTS_6 = "0006_company_created_by"
ACCOUNTS_7 = "0007_membershipjobrolechangelog"
JOB_ROLE_LOG = "accounts_membershipjobrolechangelog"
JOB_ROLE_LOG_FUNCTION = "accounts_membershipjobrolechangelog_append_only"
INVITATIONS_2 = "0002_invitation_email_token_digest"
ACCESS_2 = "0002_changelog_sequence_and_approval"
ACCESS_3 = "0003_approval_rollback_guard"
ACCESS_4 = "0004_changelog_created_kind"
ACCESS_TABLES = {"access_permission", "access_membershippermission", "access_accesschangelog"}
ROLE_TABLES = {"accounts_jobrole", "accounts_membershipjobrole"}
# teams depends on accounts.0003, so reversing that reverses teams too.
TEAM_TABLES = {"teams_team", "teams_teammembership", "teams_teamchangelog"}
# invitations depends on accounts.0003 as well, so reversing that reverses it too.
INVITATION_TABLES = {"invitations_invitation", "invitations_invitationjobrole"}
TEAM_FUNCTION = "teams_teamchangelog_append_only"
# availability depends on accounts.0003 as well (Stage 11.4), so reversing that reverses it too.
AVAILABILITY_TABLES = {
    "availability_memberavailability", "availability_memberworkinghours",
    "availability_membertimeoff", "availability_availabilitychangelog",
}
# pipelines, sources, contacts and leads depend on accounts.0003 too (Stage L1a), so reversing that
# reverses them as well; leads.0001 refuses to reverse while lead activity exists (none here).
L1A_TABLES = {
    "pipelines_board", "pipelines_stage", "sources_channel", "sources_vendor", "sources_source",
    "contacts_contact", "contacts_contactpoint", "leads_lead", "leads_property", "leads_propertylien",
    "leads_leadcontact", "leads_leadproperty", "leads_leadseat", "leads_leadstagehistory", "leads_leadevent",
    "leads_leadnote", "leads_tag", "leads_leadtag", "leads_leadattribution", "leads_leadcounter",
    "leads_leadgaterecord",  # D2.2c-2 Phase 2 (leads.0005; refuses to reverse while a record exists, none here)
}
L1A_APPS = ("pipelines", "sources", "contacts", "leads")
# D2.2c-1: the move-form option tables (deal_settings.0001 depends on accounts.0003 only).
# D2.2c-2 Phase 1: + deal types (deal_settings.0002), and deals (deals.0001: depends on leads.0001,
# deal_settings.0002 and accounts.0003; it refuses to reverse while a deal exists, none here).
DEAL_SETTINGS_TABLES = {
    "deal_settings_movereason", "deal_settings_cancellationcategory", "deal_settings_cancellationreason",
    "deal_settings_dealtype",
    "deal_settings_handoffdefaults",  # D2.2c-3 H5 (deal_settings.0004: depends on accounts.0003)
}
DEALS_TABLES = {"deals_deal", "deals_expense"}  # + D2.3b-2 expenses (deals.0003; none here)
LEADS_FUNCTION = "leads_append_only"
LEADS_TRIGGERS = ["leads_leadevent", "leads_leadgaterecord", "leads_leadstagehistory"]  # + D2.2c-2 Phase 2
AVAILABILITY_LOG = "availability_availabilitychangelog"
AVAILABILITY_FUNCTION = "availability_availabilitychangelog_append_only"
# D2.2c-2 Phase 1: the deal-type and deal guards (refuse deletes; preserve deal history)
DEAL_FUNCTIONS = ["deal_settings_dealtype_guard", "deals_deal_guard", "deals_expense_guard"]  # + D2.3b-2
DEAL_TRIGGER_TABLES = ["deal_settings_dealtype", "deals_deal", "deals_expense"]
MEMBERSHIP = "accounts_companymembership"
USER = "accounts_user"
NO_VERIFIED = {USER: ["email_verified_at", "credentials_version"]}  # accounts.0004/0005 add them; reversing drops them
COMPANY = "accounts_company"
NO_CREATOR = {COMPANY: ["created_by_id"]}  # accounts.0006 adds it; reversing drops it
INVITATION = "invitations_invitation"
NO_EMAIL_TOKEN = {INVITATION: ["email_token_digest"]}  # invitations.0002 adds it; reversing drops it
SHAPE = ("columns", "constraints", "indexes", "triggers")


@pytest.fixture
def seeded(transactional_db, world):
    """Real services and the real catalog sync, committed."""
    role = JobRole.objects.create(company=world["c1"], name="Sales", slug="sales")
    assign_job_role(world["user"], role)
    set_permission_override(Actor.system(), world["user"], OverrideSpec("leads.delete", "grant"))
    change_access_level(Actor.system(), world["ro"], "user")
    change_access_level(Actor.system(), world["ro"], "read_only")
    for model in (CompanyMembership, JobRole, MembershipJobRole, Permission,
                  MembershipPermission, AccessChangeLog):
        assert model._default_manager.exists(), model
    return world


def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


def shape(print_of):
    return {k: print_of[k] for k in SHAPE}


def count(table):
    return rows(f'SELECT count(*) FROM "{table}"')[0][0]


def test_rollback_and_reapply_access_0001(seeded):
    assert not connection.in_atomic_block  # really transactional
    baseline = fingerprint()
    unrelated = [t for t in table_names() if t not in ACCESS_TABLES]
    where = {"django_migrations": "t.app <> 'access'"}
    records = data_snapshot(unrelated, where=where)
    assert records[MEMBERSHIP][0] == 4 and records["accounts_membershipjobrole"][0] == 1

    assert planned(("access", None)) == [
        (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True),
        (f"access.{ACCESS_2}", True), ("access.0001_initial", True),
    ]
    try:
        output = guarded_migrate("access", "zero")
        assert "Unapplying access.0001_initial" in output
        assert table_names() == sorted(unrelated)  # exactly the three tables are gone
        reduced = fingerprint()
        # Only the triggers of other apps (job-role log, availability, deal types and deals, leads, teams) are left.
        assert [f[0] for f in reduced["functions"]] == [JOB_ROLE_LOG_FUNCTION, AVAILABILITY_FUNCTION, *DEAL_FUNCTIONS, LEADS_FUNCTION, TEAM_FUNCTION]
        assert [t[0] for t in reduced["triggers"]] == [JOB_ROLE_LOG, AVAILABILITY_LOG, *DEAL_TRIGGER_TABLES, *LEADS_TRIGGERS, "teams_teamchangelog"]
        assert shape(reduced) == shape(fingerprint(exclude_tables=ACCESS_TABLES))
        assert shape(reduced) == {
            k: [i for i in baseline[k] if i[0] not in ACCESS_TABLES] for k in SHAPE
        }
        assert data_snapshot(unrelated, where=where) == records
        assert applied("access") == []
    finally:
        output = guarded_migrate("access")

    assert "Applying access.0001_initial" in output
    assert fingerprint() == baseline
    assert data_snapshot(unrelated, where=where) == records
    assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3, ACCESS_4]
    assert pending_forward() == []
    assert [count(t) for t in sorted(ACCESS_TABLES)] == [0, 0, 0]  # rollback destroys access data
    catalog_sync.sync()
    assert Permission.objects.filter(is_active=True).count() == 39


def test_rollback_and_reapply_accounts_0003_with_access_0001(seeded):
    assert not connection.in_atomic_block
    baseline = fingerprint()
    gone = ACCESS_TABLES | ROLE_TABLES | TEAM_TABLES | INVITATION_TABLES | {JOB_ROLE_LOG} | AVAILABILITY_TABLES | L1A_TABLES | DEAL_SETTINGS_TABLES | DEALS_TABLES
    unrelated = [t for t in table_names() if t not in gone and t not in (MEMBERSHIP, USER, COMPANY)]
    where = {"django_migrations": f"NOT (t.app IN ('access', 'teams', 'invitations', 'availability', 'pipelines', 'sources', 'contacts', 'leads', 'deal_settings', 'deals') OR (t.app = 'accounts' AND t.name IN ('{ACCOUNTS_3}', '{ACCOUNTS_4}', '{ACCOUNTS_5}', '{ACCOUNTS_6}', '{ACCOUNTS_7}')))"}
    records = data_snapshot(unrelated, where=where)
    companies = data_snapshot([COMPANY], without_columns=NO_CREATOR)
    memberships = data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]})
    users = data_snapshot([USER], without_columns=NO_VERIFIED)
    levels = dict(rows(f"SELECT access_level, count(*) FROM {MEMBERSHIP} GROUP BY 1"))
    assert levels == {"admin": 1, "user": 2, "read_only": 1}

    assert planned(("accounts", ACCOUNTS_2)) == [
        ("teams.0001_initial", True), ("leads.0006_lead_offer_pct", True),  # D2.3b-1
        ("leads.0005_leadgaterecord", True), ("leads.0004_lead_board_live_idx", True),
        ("leads.0003_leadcontact_roles_side_label", True),
        ("leads.0002_lead_created_by", True), ("deals.0003_expense", True),  # D2.3b-2
        ("deals.0002_deal_editing", True),  # D2.3b-1
        ("deals.0001_initial", True), ("leads.0001_initial", True),
        ("sources.0001_initial", True),
        ("pipelines.0001_initial", True), (f"invitations.{INVITATIONS_2}", True), ("invitations.0001_initial", True),
        ("deal_settings.0004_handoffdefaults", True),  # D2.2c-3 H5
        ("deal_settings.0003_option_identity_keys", True), ("deal_settings.0002_dealtype", True),
        ("deal_settings.0001_initial", True),
        ("contacts.0002_contact_version_and_naming_rule", True),
        ("contacts.0001_initial", True), ("availability.0001_initial", True), (f"accounts.{ACCOUNTS_7}", True), (f"accounts.{ACCOUNTS_6}", True), (f"accounts.{ACCOUNTS_5}", True), (f"accounts.{ACCOUNTS_4}", True), (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True),
        (f"access.{ACCESS_2}", True), ("access.0001_initial", True), (f"accounts.{ACCOUNTS_3}", True),
    ]
    try:
        output = guarded_migrate("accounts", "0002")
        assert f"Unapplying accounts.{ACCOUNTS_3}" in output
        assert "Unapplying access.0001_initial" in output
        assert table_names() == sorted([*unrelated, MEMBERSHIP, USER, COMPANY])
        reduced = fingerprint()
        assert reduced["functions"] == [] and reduced["triggers"] == []
        # Unrelated tables keep their exact shape.
        keep = gone | {MEMBERSHIP, USER, COMPANY}
        assert shape(fingerprint(exclude_tables=keep)) == {
            k: [i for i in baseline[k] if i[0] not in keep] for k in SHAPE
        }
        # The membership table loses only what accounts.0003 added.
        columns = {c[1] for c in reduced["columns"] if c[0] == MEMBERSHIP}
        assert columns == {c[1] for c in baseline["columns"] if c[0] == MEMBERSHIP} - {"access_level"}
        dropped = {c[1] for c in baseline["constraints"] if c[0] == MEMBERSHIP} - {
            c[1] for c in reduced["constraints"] if c[0] == MEMBERSHIP
        }
        assert dropped == {
            "accounts_membership_access_level_valid",
            "accounts_membership_company_id_unique",
            "accounts_companymembership_access_level_not_null",  # PG 18 names NOT NULLs
        }
        user_columns = {c[1] for c in reduced["columns"] if c[0] == USER}
        assert user_columns == {c[1] for c in baseline["columns"] if c[0] == USER} - {"email_verified_at", "credentials_version"}
        assert data_snapshot([USER], without_columns=NO_VERIFIED) == users
        company_columns = {c[1] for c in reduced["columns"] if c[0] == COMPANY}
        assert company_columns == {c[1] for c in baseline["columns"] if c[0] == COMPANY} - {"created_by_id"}
        assert data_snapshot([COMPANY], without_columns=NO_CREATOR) == companies
        assert data_snapshot(unrelated, where=where) == records
        assert data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]}) == memberships
        assert applied("accounts") == ["0001_initial", ACCOUNTS_2] and applied("access") == []
        assert applied("availability") == []
        assert [applied(app) for app in L1A_APPS] == [[], [], [], []]
        assert applied("deal_settings") == []
        assert applied("deals") == []
    finally:
        output = guarded_migrate()

    assert f"Applying accounts.{ACCOUNTS_3}" in output and "Applying access.0001_initial" in output
    assert fingerprint() == baseline
    assert pending_forward() == []
    assert data_snapshot(unrelated, where=where) == records
    assert data_snapshot([MEMBERSHIP], without_columns={MEMBERSHIP: ["access_level"]}) == memberships
    assert data_snapshot([USER], without_columns=NO_VERIFIED) == users
    assert data_snapshot([COMPANY], without_columns=NO_CREATOR) == companies
    # Documented data loss: the levels return as the migration default.
    assert dict(rows(f"SELECT access_level, count(*) FROM {MEMBERSHIP} GROUP BY 1")) == {"user": 4}
    assert [count(t) for t in sorted(gone)] == [0] * len(gone)



def test_rollback_and_reapply_accounts_0006_keeps_every_company(seeded):
    """Stage 10, step 6: reversing accounts.0006 drops only created_by (and its index and foreign
    key); every company row stays. Reapplying brings the column back empty: attribution, and with
    it every account's self-service creation count, is lost (documented)."""
    from apps.accounts.models import Company, User

    assert not connection.in_atomic_block
    creator = User.objects.get(pk=seeded["user"].user_id)
    created = Company.objects.create(name="Self service", slug="self-service", created_by=creator)
    assert Company.objects.filter(created_by__isnull=True).exists()  # older companies stay NULL
    baseline = fingerprint()
    # accounts.0007 (the job-role log, empty here) depends on 0006, so it is reversed first.
    unrelated = [t for t in table_names() if t not in (COMPANY, JOB_ROLE_LOG)]
    where = {"django_migrations": f"NOT (t.app = 'accounts' AND t.name IN ('{ACCOUNTS_6}', '{ACCOUNTS_7}'))"}
    records = data_snapshot(unrelated, where=where)
    companies = data_snapshot([COMPANY], without_columns=NO_CREATOR)

    assert planned(("accounts", ACCOUNTS_5)) == [(f"accounts.{ACCOUNTS_7}", True), (f"accounts.{ACCOUNTS_6}", True)]
    try:
        output = guarded_migrate("accounts", ACCOUNTS_5.split("_")[0])
        assert f"Unapplying accounts.{ACCOUNTS_6}" in output
        reduced = fingerprint()
        assert {c[1] for c in reduced["columns"] if c[0] == COMPANY} == (
            {c[1] for c in baseline["columns"] if c[0] == COMPANY} - {"created_by_id"})
        assert not [i for i in reduced["indexes"] if i[0] == COMPANY and "created_by" in str(i)]
        assert not [c for c in reduced["constraints"] if c[0] == COMPANY and "created_by" in str(c)]
        assert JOB_ROLE_LOG not in table_names()
        assert shape(fingerprint(exclude_tables={COMPANY, JOB_ROLE_LOG})) == {
            k: [i for i in baseline[k] if i[0] not in (COMPANY, JOB_ROLE_LOG)] for k in SHAPE
        }
        assert data_snapshot([COMPANY], without_columns=NO_CREATOR) == companies
        assert data_snapshot(unrelated, where=where) == records
        assert ACCOUNTS_6 not in applied("accounts")
    finally:
        output = guarded_migrate()

    assert f"Applying accounts.{ACCOUNTS_6}" in output
    assert fingerprint() == baseline
    assert pending_forward() == []
    assert data_snapshot([COMPANY], without_columns=NO_CREATOR) == companies
    assert data_snapshot(unrelated, where=where) == records
    assert rows(f"SELECT count(*) FROM {COMPANY} WHERE created_by_id IS NOT NULL") == [(0,)]
    assert Company.objects.filter(pk=created.pk).exists()


def test_rollback_and_reapply_invitations_0002_keeps_every_invitation(seeded):
    """Stage 10, step 8: reversing invitations.0002 drops only email_token_digest (and its unique
    constraint and index); every invitation row, its copy link and state stay. Reapplying brings
    the column back empty, so the invitations behave as legacy (copy-link only) until a resend or
    send-link emails a new link (documented)."""
    from apps.access.actors import Actor
    from apps.invitations import services as invitation_services
    from apps.invitations.models import Invitation

    assert not connection.in_atomic_block
    mailed = invitation_services.create_invitation(Actor.api(seeded["admin"]), seeded["c1"].pk, "mailed@example.com")
    old = invitation_services.create_invitation(Actor.api(seeded["admin"]), seeded["c1"].pk, "legacy@example.com")
    Invitation.objects.filter(pk=old.invitation.pk).update(email_token_digest=None)
    assert Invitation.objects.filter(email_token_digest__isnull=False).count() == 1
    baseline = fingerprint()
    unrelated = [t for t in table_names() if t != INVITATION]
    where = {"django_migrations": f"NOT (t.app = 'invitations' AND t.name = '{INVITATIONS_2}')"}
    records = data_snapshot(unrelated, where=where)
    invitations = data_snapshot([INVITATION], without_columns=NO_EMAIL_TOKEN)
    assert invitations[INVITATION][0] == 2

    assert planned(("invitations", "0001_initial")) == [(f"invitations.{INVITATIONS_2}", True)]
    try:
        output = guarded_migrate("invitations", "0001")
        assert f"Unapplying invitations.{INVITATIONS_2}" in output
        reduced = fingerprint()
        assert {c[1] for c in reduced["columns"] if c[0] == INVITATION} == (
            {c[1] for c in baseline["columns"] if c[0] == INVITATION} - {"email_token_digest"})
        assert not [i for i in reduced["indexes"] if i[0] == INVITATION and "email_token" in str(i)]
        assert not [c for c in reduced["constraints"] if c[0] == INVITATION and "email_token" in str(c)]
        assert shape(fingerprint(exclude_tables={INVITATION})) == {
            k: [i for i in baseline[k] if i[0] != INVITATION] for k in SHAPE
        }
        assert data_snapshot([INVITATION], without_columns=NO_EMAIL_TOKEN) == invitations
        assert data_snapshot(unrelated, where=where) == records
        assert INVITATIONS_2 not in applied("invitations")
    finally:
        output = guarded_migrate()

    assert f"Applying invitations.{INVITATIONS_2}" in output
    assert fingerprint() == baseline
    assert pending_forward() == []
    assert data_snapshot([INVITATION], without_columns=NO_EMAIL_TOKEN) == invitations
    assert data_snapshot(unrelated, where=where) == records
    assert rows(f"SELECT count(*) FROM {INVITATION} WHERE email_token_digest IS NOT NULL") == [(0,)]
    # The copy link survived and the invitation now behaves as legacy.
    assert invitation_services.preview_invitation(mailed.token).next_step == "confirm_email"


LOG = "access_accesschangelog"


def columns():
    return {c[1] for c in fingerprint()["columns"] if c[0] == LOG}


def constraint_names():
    return {c[1] for c in fingerprint()["constraints"] if c[0] == LOG}


def kinds():
    return dict(rows(f"SELECT kind, count(*) FROM {LOG} GROUP BY 1"))


def pending(world, email="pending@example.com"):
    return world["member"](world["c1"], email, "user", status="pending")


def add_approval(world):
    """An approval, as an Admin would make it (the system is trusted and needs no membership)."""
    target = pending(world, "approval@example.com")
    services.approve_pending_access(Actor.system(), target, services.pending_access_version(target))


def add_creation_record(world):
    services.record_membership_created(Actor.system(), pending(world, "created@example.com"))


def unchanged_by_a_refusal(world, target_migration, name, message):
    """The refusal changes nothing the refused step would have: rows, schema, records."""
    before = fingerprint()
    others = [t for t in table_names() if t != LOG]
    records = data_snapshot(others)
    log = data_snapshot([LOG])
    applied_before = applied("access")
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("access", target_migration)
    assert name in str(refusal.value) and message in str(refusal.value)
    assert fingerprint() == before
    assert data_snapshot(others) == records and data_snapshot([LOG]) == log
    assert applied("access") == applied_before


def test_rollback_of_access_0004_without_creation_records(seeded):
    """The "created" kind goes; every other audit row, with its sequence, stays."""
    baseline = fingerprint()
    log = data_snapshot([LOG])
    others = [t for t in table_names() if t != LOG]
    records = data_snapshot(others, where={"django_migrations": f"t.name <> '{ACCESS_4}'"})
    assert planned(("access", ACCESS_3)) == [(f"access.{ACCESS_4}", True)]
    assert "created" not in kinds()
    try:
        output = guarded_migrate("access", ACCESS_3)
        assert f"Unapplying access.{ACCESS_4}" in output
        assert data_snapshot([LOG]) == log  # not one audit row touched, sequence included
        assert data_snapshot(others, where={"django_migrations": f"t.name <> '{ACCESS_4}'"}) == records
        assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3]
    finally:
        guarded_migrate("access")
    assert fingerprint() == baseline and pending_forward() == [] and data_snapshot([LOG]) == log


def test_rollback_of_access_0004_is_refused_while_creation_records_exist(seeded):
    add_creation_record(seeded)
    assert kinds()["created"] == 1
    unchanged_by_a_refusal(seeded, ACCESS_3, "access.0004", "'created' audit row")
    assert kinds()["created"] == 1  # the record is still there


def test_rollback_of_access_0004_may_go_ahead_when_only_approvals_exist(seeded):
    """Approvals only matter to the older schema: stepping back to 0003 keeps them."""
    add_approval(seeded)
    log = data_snapshot([LOG])
    try:
        guarded_migrate("access", ACCESS_3)
        assert data_snapshot([LOG]) == log
    finally:
        guarded_migrate("access")
    assert data_snapshot([LOG]) == log and pending_forward() == []


def test_rollback_to_access_0001_without_approvals_drops_only_the_sequence(seeded):
    baseline = fingerprint()
    others = [t for t in table_names() if t != LOG]
    skip = f"t.name NOT IN ('{ACCESS_2}', '{ACCESS_3}', '{ACCESS_4}')"
    records = data_snapshot(others, where={"django_migrations": skip})
    log = data_snapshot([LOG], without_columns={LOG: ["sequence"]})
    assert "sequence" in columns() and count(LOG) > 0 and not {"approved", "created"} & set(kinds())
    assert planned(("access", "0001_initial")) == [
        (f"access.{ACCESS_4}", True), (f"access.{ACCESS_3}", True), (f"access.{ACCESS_2}", True),
    ]
    try:
        output = guarded_migrate("access", "0001_initial")
        for name in (ACCESS_4, ACCESS_3, ACCESS_2):
            assert f"Unapplying access.{name}" in output
        assert "sequence" not in columns()
        assert "access_log_target_sequence_unique" not in constraint_names()
        assert data_snapshot([LOG]) == log  # the same rows, minus the column
        assert data_snapshot(others, where={"django_migrations": skip}) == records
        assert applied("access") == ["0001_initial"]
    finally:
        guarded_migrate("access")
    assert fingerprint() == baseline and pending_forward() == []
    # Documented: the order numbers are gone for good, so these rows are unordered.
    assert rows(f"SELECT count(*) FROM {LOG} WHERE sequence IS NOT NULL")[0][0] == 0
    assert data_snapshot([LOG], without_columns={LOG: ["sequence"]}) == log


def test_rollback_to_access_0001_is_refused_while_approvals_exist(seeded):
    add_approval(seeded)
    approvals = kinds()["approved"]
    others = [t for t in table_names() if t != LOG]
    log = data_snapshot([LOG])
    try:
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("access", "0001_initial")
        assert "access.0002" in str(refusal.value) and "'approved' audit row" in str(refusal.value)
        # access.0004 had nothing to refuse and is its own transaction: it was undone;
        # 0003 refused before changing anything, so 0002 and 0003 are still applied.
        assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3]
        assert "sequence" in columns()
        assert data_snapshot([LOG]) == log and kinds()["approved"] == approvals
        assert data_snapshot(others)  # unrelated data untouched
    finally:
        guarded_migrate("access")
    assert applied("access") == ["0001_initial", ACCESS_2, ACCESS_3, ACCESS_4]
    assert pending_forward() == [] and data_snapshot([LOG]) == log and kinds()["approved"] == approvals


def test_rollback_to_access_0001_is_refused_while_creation_records_exist(seeded):
    add_creation_record(seeded)
    unchanged_by_a_refusal(seeded, "0001_initial", "access.0004", "'created' audit row")


def test_a_refusal_never_touches_the_append_only_trigger(seeded):
    add_approval(seeded)
    before = [t for t in fingerprint()["triggers"] if t[0] == LOG]
    try:
        with pytest.raises(IrreversibleError):
            guarded_migrate("access", "0001_initial")
    finally:
        guarded_migrate("access")
    assert [t for t in fingerprint()["triggers"] if t[0] == LOG] == before and before


# --- accounts.0007: the job-role change log (Stage 11.1) ------------------------------------------


def test_rollback_and_reapply_accounts_0007_while_the_log_is_empty(seeded):
    """Reversing drops the log table, its trigger and function only; every other table, row and
    schema object stays. Reapplying restores the identical schema."""
    assert not connection.in_atomic_block
    assert count(JOB_ROLE_LOG) == 0
    baseline = fingerprint()
    others = [t for t in table_names() if t != JOB_ROLE_LOG]
    where = {"django_migrations": f"NOT (t.app = 'accounts' AND t.name = '{ACCOUNTS_7}')"}
    records = data_snapshot(others, where=where)

    assert planned(("accounts", ACCOUNTS_6)) == [(f"accounts.{ACCOUNTS_7}", True)]
    try:
        output = guarded_migrate("accounts", ACCOUNTS_6.split("_")[0])
        assert f"Unapplying accounts.{ACCOUNTS_7}" in output
        assert JOB_ROLE_LOG not in table_names()
        assert rows("SELECT count(*) FROM pg_proc WHERE proname = %s", [JOB_ROLE_LOG_FUNCTION]) == [(0,)]
        assert shape(fingerprint(exclude_tables={JOB_ROLE_LOG})) == {
            k: [i for i in baseline[k] if i[0] != JOB_ROLE_LOG] for k in SHAPE
        }
        assert data_snapshot(others, where=where) == records
        assert ACCOUNTS_7 not in applied("accounts")
    finally:
        output = guarded_migrate()

    assert f"Applying accounts.{ACCOUNTS_7}" in output
    assert fingerprint() == baseline and pending_forward() == []
    assert data_snapshot(others, where=where) == records


def test_rollback_of_accounts_0007_is_refused_while_the_log_has_rows(seeded):
    """The guard runs first in reverse: nothing is dropped, every row and the schema stay."""
    from apps.accounts.services import assign_member_job_role

    role = JobRole.objects.create(company=seeded["c1"], name="Operations", slug="operations")
    assign_member_job_role(Actor.system(), seeded["c1"].pk, seeded["user"].pk, role.pk)
    assert count(JOB_ROLE_LOG) == 1
    before = fingerprint()
    records = data_snapshot(table_names())
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("accounts", ACCOUNTS_6.split("_")[0])
    assert "accounts.0007" in str(refusal.value) and "job-role audit row" in str(refusal.value)
    assert fingerprint() == before and data_snapshot(table_names()) == records
    assert ACCOUNTS_7 in applied("accounts") and pending_forward() == []
