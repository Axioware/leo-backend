"""
Stage L1b-4a.1 on PostgreSQL: the safeguards of contacts.0002 and leads.0003.

leads.0003 converts the retired roles in place (co_owner -> family, representative -> other), writes
one ``contact_role_migrated`` event per converted link (the auditable mapping), invents no primary,
stops on an unexpected role, and reverses only when nothing would be lost. contacts.0002 stops on an
organisation-only record of a kind that may not be one, and refuses to reverse while a last-name-only
person exists. Every test ends on the full schema (``guarded_migrate()``) and checks the fingerprint.
Transactional test mode; every migrate is target-verified by ``guarded_migrate``.
"""

import uuid

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.pg_schema import data_snapshot, fingerprint, guarded_migrate, pending_forward, rows, table_names
from apps.contacts.models import Contact
from apps.leads import contacts, services
from apps.leads.models import Lead, LeadContact, LeadEvent

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

LEADS_0003 = "0003_leadcontact_roles_side_label"
CONTACTS_0002 = "0002_contact_version_and_naming_rule"


def applied(app):
    return [r[0] for r in rows("SELECT name FROM django_migrations WHERE app = %s ORDER BY name", [app])]


def execute(statement, params=None):
    with connection.cursor() as cur:
        cur.execute(statement, params)


def a_lead(s):
    admin = s["admin"]
    return services.create_lead(Actor.api(admin), admin.company_id, get_effective(admin),
                                services.NewLead(first_name="Pat")).lead


def raw_link(s, lead, contact, role):
    """A LeadContact row in the leads.0002 schema (no side / label columns)."""
    pk = uuid.uuid4()
    execute(
        'INSERT INTO "leads_leadcontact" (id, company_id, lead_id, contact_id, role, is_primary, position, created_at) '
        "VALUES (%s, %s, %s, %s, %s, false, 5, %s)",
        [pk, s["c1"].pk, lead.pk, contact.pk, role, timezone.now()],
    )
    return pk


def role_of(pk):
    return rows('SELECT role FROM "leads_leadcontact" WHERE id = %s', [pk])[0][0]


def test_0003_converts_legacy_roles_with_an_auditable_mapping_and_reverses(crm, capsys):
    s = crm
    lead = a_lead(s)
    co_owner = Contact.objects.create(company=s["c1"], first_name="Co")
    rep = Contact.objects.create(company=s["c1"], first_name="Rep")
    baseline = fingerprint()
    try:
        guarded_migrate("leads", "0002")
        a = raw_link(s, lead, co_owner, "co_owner")
        b = raw_link(s, lead, rep, "representative")
        primaries = rows('SELECT id FROM "leads_leadcontact" WHERE is_primary ORDER BY id')
        capsys.readouterr()
        guarded_migrate("leads", LEADS_0003)
        assert "converted 2 legacy contact role(s)" in capsys.readouterr().out
        assert (role_of(a), role_of(b)) == ("family", "other")
        assert rows('SELECT id FROM "leads_leadcontact" WHERE is_primary ORDER BY id') == primaries  # none invented
        assert rows('SELECT side, label, position FROM "leads_leadcontact" WHERE id = %s', [a]) == [("", "", 5)]
        events = {e.data["link"]: e for e in LeadEvent.objects.filter(kind="contact_role_migrated")}
        assert set(events) == {str(a), str(b)}
        assert events[str(a)].data == {"link": str(a), "contact": str(co_owner.pk), "old": "co_owner", "new": "family",
                                       "migration": "leads.0003"}
        assert events[str(b)].data["old"] == "representative" and events[str(b)].data["new"] == "other"
        assert all(e.source == "system" and e.actor_id is None and e.lead_id == lead.pk for e in events.values())

        # Reverse restores exactly what was converted (from the events); the plain seller is untouched.
        guarded_migrate("leads", "0002")
        assert (role_of(a), role_of(b)) == ("co_owner", "representative")
        assert LeadEvent.objects.filter(kind="contact_role_migrated").count() == 2  # append-only: they stay
        guarded_migrate("leads", LEADS_0003)
        assert (role_of(a), role_of(b)) == ("family", "other")
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []
    assert LeadContact.objects.filter(lead=lead).count() == 3


def test_0003_stops_on_an_unexpected_role_and_changes_nothing(crm):
    s = crm
    lead = a_lead(s)
    odd = Contact.objects.create(company=s["c1"], first_name="Odd")
    baseline = fingerprint()
    try:
        guarded_migrate("leads", "0002")
        definition = rows(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'leads_lc_role_valid'"
        )[0][0]
        # Simulate data that slipped past the old check (e.g. written while it was not valid).
        execute('ALTER TABLE "leads_leadcontact" DROP CONSTRAINT "leads_lc_role_valid"')
        bad = raw_link(s, lead, odd, "landlord")
        before = fingerprint()
        records = data_snapshot(table_names())
        with pytest.raises(RuntimeError) as stopped:
            guarded_migrate("leads", LEADS_0003)
        assert "unexpected role(s) ['landlord']" in str(stopped.value) and str(bad) in str(stopped.value)
        assert "Nothing was changed" in str(stopped.value)
        assert fingerprint() == before and data_snapshot(table_names()) == records
        assert applied("leads") == ["0001_initial", "0002_lead_created_by"]
        execute('DELETE FROM "leads_leadcontact" WHERE id = %s', [bad])
        execute(f'ALTER TABLE "leads_leadcontact" ADD CONSTRAINT "leads_lc_role_valid" {definition}')
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []


def test_0003_reverse_is_refused_while_a_side_or_label_exists(crm):
    s = crm
    lead = a_lead(s)
    admin = s["admin"]
    contacts.add_contact(Actor.api(admin), admin.company_id, get_effective(admin), lead.pk,
                         Lead.objects.get(pk=lead.pk).version, role="realtor", side="seller", person={"first_name": "Ana"})
    baseline = fingerprint()
    try:
        guarded_migrate("leads", LEADS_0003)  # 0006 (no Offer %), 0005 (no gate record) and 0004 (index only) reverse first; 0003's refusal is under test
        before = fingerprint()
        records = data_snapshot(table_names())
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "0002")
        assert "leads.0003" in str(refusal.value) and "side or a label" in str(refusal.value)
        assert fingerprint() == before and data_snapshot(table_names()) == records
        assert applied("leads")[-1] == LEADS_0003
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []


def test_0003_reverse_is_refused_for_a_role_l1a_never_had(crm):
    s = crm
    lead = a_lead(s)
    admin = s["admin"]
    contacts.add_contact(Actor.api(admin), admin.company_id, get_effective(admin), lead.pk,
                         Lead.objects.get(pk=lead.pk).version, role="family", person={"first_name": "Kin"})
    baseline = fingerprint()
    try:
        guarded_migrate("leads", LEADS_0003)  # 0006 (no Offer %), 0005 (no gate record) and 0004 (index only) reverse first
        before = fingerprint()
        with pytest.raises(IrreversibleError) as refusal:
            guarded_migrate("leads", "0002")
        assert "role L1a did not have" in str(refusal.value)
        assert fingerprint() == before and applied("leads")[-1] == LEADS_0003
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []


def test_contacts_0002_stops_on_an_organisation_only_record_of_another_kind(crm):
    s = crm
    baseline = fingerprint()
    try:
        guarded_migrate("contacts", "0001")
        pk = uuid.uuid4()
        now = timezone.now()
        execute(
            'INSERT INTO "contacts_contact" (id, created_at, updated_at, company_id, kind, first_name, last_name, '
            "company_name, notes) VALUES (%s, %s, %s, %s, 'seller', '', '', 'Acme Holdings', '')",
            [pk, now, now, s["c1"].pk],
        )
        before = fingerprint()
        with pytest.raises(RuntimeError) as stopped:
            guarded_migrate("contacts", CONTACTS_0002)
        assert "1 contact(s) would break the new naming rule" in str(stopped.value) and str(pk) in str(stopped.value)
        assert "Acme" not in str(stopped.value)  # ids only, never names
        assert fingerprint() == before and applied("contacts") == ["0001_initial"]
        execute('UPDATE "contacts_contact" SET first_name = %s WHERE id = %s', ["Fixed", pk])
        guarded_migrate("contacts", CONTACTS_0002)
        assert rows('SELECT version FROM "contacts_contact" WHERE id = %s', [pk]) == [(1,)]
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []


def test_contacts_0002_reverse_is_refused_while_a_last_name_only_person_exists(crm):
    s = crm
    person = Contact.objects.create(company=s["c1"], last_name="Lee")
    before = fingerprint()
    with pytest.raises(IrreversibleError) as refusal:
        guarded_migrate("contacts", "0001")
    assert "only a last name" in str(refusal.value) and str(person.pk) in str(refusal.value)
    assert fingerprint() == before and applied("contacts")[-1] == CONTACTS_0002


def test_contacts_0002_reverses_and_reapplies_while_every_person_fits_the_old_rule(crm):
    s = crm
    Contact.objects.create(company=s["c1"], first_name="Pat")
    Contact.objects.create(company=s["c1"], kind="title_company", company_name="Acme Title")
    baseline = fingerprint()
    try:
        output = guarded_migrate("contacts", "0001")
        assert f"Unapplying contacts.{CONTACTS_0002}" in output
        columns = {c[1] for c in fingerprint()["columns"] if c[0] == "contacts_contact"}
        assert "version" not in columns
        names = {c[1] for c in fingerprint()["constraints"] if c[0] == "contacts_contact"}
        assert "contacts_contact_has_a_name" in names and "contacts_contact_has_a_name_v2" not in names
    finally:
        guarded_migrate()
    assert fingerprint() == baseline and pending_forward() == []
