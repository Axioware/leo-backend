"""
Stage L1a on PostgreSQL: what the DATABASE refuses, independently of the models.

Rows are written with ``bulk_create`` or raw SQL (which skip ``save()`` and its
``check_same_company``), so a refusal here comes from a composite foreign key, a unique or check
constraint, or the append-only trigger. Each statement runs in a savepoint; everything rolls back.
"""

import importlib

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.access.tests.pg.pg_schema import rows
from apps.contacts.models import Contact, ContactPoint
from apps.leads.models import Lead, LeadContact, LeadEvent, LeadProperty, LeadSeat, LeadStageHistory, Property
from apps.pipelines.models import Board, Stage
from apps.sources.models import Channel, Vendor

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

FOREIGN_KEY, UNIQUE, CHECK, TRIGGER = "23503", "23505", "23514", "23000"


def _declared():
    keys = {}
    for app in ("pipelines", "sources", "contacts", "leads"):
        keys.update(importlib.import_module(f"apps.{app}.migrations.0001_initial").COMPOSITE_FOREIGN_KEYS)
    return keys


COMPOSITE = _declared()
TRIPLE = {
    "leads_lead_company_board_stage_fk": ("leads_lead", ["company_id", "board_id", "stage_id"]),
    "leads_history_company_board_to_stage_fk": ("leads_leadstagehistory", ["company_id", "board_id", "to_stage_id"]),
}


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause
    return cause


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


def stage(s, company="c1", board="active_leads", key="new_leads"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board, key=key)


def raw_lead(s, company="c1", number=1, st=None, **fields):
    st = st or stage(s, company)
    now = timezone.now()
    values = dict(company=s[company], number=number, board=st.board, stage=st, stage_entered_at=now,
                  created_at=now, updated_at=now)
    values.update(fields)
    return lambda: Lead.objects.bulk_create([Lead(**values)])


def a_lead(s, company="c1", number=1):
    raw_lead(s, company, number)()
    return Lead.objects.get(company=s[company], number=number)


# --- structure ------------------------------------------------------------------------------


def test_every_declared_company_key_exists():
    assert len(COMPOSITE) == 25
    for name, (table, column, parent) in COMPOSITE.items():
        assert fk_shape(name) == [(table, parent, "s", False, True, ["company_id", column], ["company_id", "id"])], name


def test_the_creator_key_exists():
    assert fk_shape("leads_lead_company_created_by_fk") == [
        ("leads_lead", "accounts_companymembership", "s", False, True, ["company_id", "created_by_id"], ["company_id", "id"])
    ]


def test_the_board_stage_keys_exist():
    for name, (table, columns) in TRIPLE.items():
        assert fk_shape(name) == [(table, "pipelines_stage", "s", False, True, columns, ["company_id", "board_id", "id"])]


def test_append_only_triggers_exist():
    found = rows(
        "SELECT c.relname, t.tgname, p.proname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal AND c.relname LIKE 'leads_%%' ORDER BY 1"
    )
    assert found == [
        ("leads_leadevent", "leads_leadevent_append_only_trg", "leads_append_only"),
        ("leads_leadgaterecord", "leads_leadgaterecord_append_only_trg", "leads_append_only"),  # D2.2c-2 Phase 2
        ("leads_leadstagehistory", "leads_leadstagehistory_append_only_trg", "leads_append_only"),
    ]


# --- cross-company rejection ----------------------------------------------------------------


def test_lead_refuses_another_companys_board_stage_and_vendor(crm):
    foreign = stage(crm, "c2")
    own = stage(crm)
    refused(FOREIGN_KEY, None, raw_lead(crm, st=foreign))  # board and stage both foreign
    refused(FOREIGN_KEY, "leads_lead_company_vendor_fk", raw_lead(crm, vendor=crm["c2_vendor"]))
    refused(FOREIGN_KEY, "leads_lead_company_channel_fk", raw_lead(crm, channel=crm["c2_vendor"].channel))
    refused(FOREIGN_KEY, "leads_lead_company_board_fk", raw_lead(crm, st=own, board=foreign.board))
    refused(FOREIGN_KEY, "leads_lead_company_created_by_fk", raw_lead(crm, created_by=crm["other"]))
    assert not Lead.objects.exists()


def test_links_and_seats_refuse_mixed_companies(crm):
    lead = a_lead(crm)
    foreign_contact = Contact.objects.create(company=crm["c2"], first_name="X")
    foreign_property = Property.objects.create(company=crm["c2"], street_address="1 Main")
    cases = {
        "leads_lc_company_contact_fk": lambda: LeadContact.objects.bulk_create(
            [LeadContact(company=crm["c1"], lead=lead, contact=foreign_contact, role="seller")]),
        "leads_lp_company_property_fk": lambda: LeadProperty.objects.bulk_create(
            [LeadProperty(company=crm["c1"], lead=lead, property=foreign_property)]),
        "leads_seat_company_membership_fk": lambda: LeadSeat.objects.bulk_create(
            [LeadSeat(company=crm["c1"], lead=lead, role="sales", membership=crm["other"])]),
        "leads_lc_company_lead_fk": lambda: LeadContact.objects.bulk_create(
            [LeadContact(company=crm["c2"], lead=lead, contact=foreign_contact, role="seller")]),
    }
    for constraint, call in cases.items():
        refused(FOREIGN_KEY, constraint, call)


def test_pipelines_sources_and_contacts_refuse_mixed_companies(crm):
    foreign_board = Board.objects.get(company=crm["c2"], key="active_leads")
    refused(FOREIGN_KEY, "pipelines_stage_company_board_fk", lambda: Stage.objects.bulk_create(
        [Stage(company=crm["c1"], board=foreign_board, key="x", name="X", position=99)]))
    foreign_channel = Channel.objects.get(company=crm["c2"])
    refused(FOREIGN_KEY, "sources_vendor_company_channel_fk", lambda: Vendor.objects.bulk_create(
        [Vendor(company=crm["c1"], channel=foreign_channel, name="V")]))
    foreign_contact = Contact.objects.create(company=crm["c2"], first_name="X")
    refused(FOREIGN_KEY, "contacts_point_company_contact_fk", lambda: ContactPoint.objects.bulk_create(
        [ContactPoint(company=crm["c1"], contact=foreign_contact, kind="phone", value="3125550142")]))


def test_history_refuses_another_companys_actor(crm):
    lead = a_lead(crm)
    refused(FOREIGN_KEY, "leads_history_company_actor_fk", lambda: LeadStageHistory.objects.bulk_create(
        [LeadStageHistory(company=crm["c1"], lead=lead, board=lead.board, to_stage=lead.stage,
                          source="api", actor=crm["other"], created_at=timezone.now())]))


# --- board / stage consistency --------------------------------------------------------------


def test_stage_must_be_on_the_leads_board(crm):
    active, cold = stage(crm), stage(crm, board="cold_leads", key="nurture")
    refused(FOREIGN_KEY, "leads_lead_company_board_stage_fk", raw_lead(crm, st=active, stage=cold))
    lead = a_lead(crm)
    refused(FOREIGN_KEY, "leads_lead_company_board_stage_fk",
            lambda: Lead.objects.filter(pk=lead.pk).update(stage=cold))
    # Moving board AND stage together is fine.
    Lead.objects.filter(pk=lead.pk).update(board=cold.board, stage=cold)
    refused(FOREIGN_KEY, "leads_history_company_board_to_stage_fk", lambda: LeadStageHistory.objects.bulk_create(
        [LeadStageHistory(company=crm["c1"], lead=lead, board=active.board, to_stage=cold,
                          source="system", created_at=timezone.now())]))


def test_a_stage_in_use_cannot_move_to_another_board(crm):
    lead = a_lead(crm)
    other_board = Board.objects.get(company=crm["c1"], key="cold_leads")
    refused(FOREIGN_KEY, None, lambda: Stage.objects.filter(pk=lead.stage_id).update(board=other_board))


# --- uniqueness and checks ------------------------------------------------------------------


def test_uniqueness(crm):
    a_lead(crm, number=5)
    a_lead(crm, "c2", number=5)
    refused(UNIQUE, "leads_lead_company_number_unique", raw_lead(crm, number=5))
    lead = Lead.objects.get(company=crm["c1"], number=5)
    contact = Contact.objects.create(company=crm["c1"], first_name="P")
    other = Contact.objects.create(company=crm["c1"], first_name="Q")
    LeadContact.objects.create(lead=lead, contact=contact, role="seller", is_primary=True)
    refused(UNIQUE, None, lambda: LeadContact.objects.bulk_create(
        [LeadContact(company=crm["c1"], lead=lead, contact=other, role="family", is_primary=True)]))
    LeadSeat.objects.create(lead=lead, role="sales", membership=crm["user"])
    refused(UNIQUE, None, lambda: LeadSeat.objects.bulk_create(
        [LeadSeat(company=crm["c1"], lead=lead, role="sales", membership=crm["user2"])]))
    ContactPoint.objects.create(contact=contact, kind="phone", value="(312) 555-0142")
    refused(UNIQUE, None, lambda: ContactPoint.objects.create(contact=contact, kind="phone", value="312.555.0142"))
    refused(UNIQUE, None, lambda: Board.objects.bulk_create(
        [Board(company=crm["c1"], key="active_leads", name="Again", kind="sales")]))


def test_checks(crm):
    refused(CHECK, "leads_lead_asking_price_non_negative", raw_lead(crm, number=1, asking_price=-1))
    refused(CHECK, "leads_lead_temperature_valid", raw_lead(crm, number=2, temperature="lukewarm"))
    lead = a_lead(crm, number=3)
    refused(CHECK, None, lambda: LeadSeat.objects.bulk_create(
        [LeadSeat(company=crm["c1"], lead=lead, role="va", membership=crm["user"])]))
    refused(CHECK, None, lambda: Contact.objects.bulk_create([Contact(company=crm["c1"])]))


# --- append-only ----------------------------------------------------------------------------


@pytest.mark.parametrize("table", ["leads_leadevent", "leads_leadstagehistory"])
@pytest.mark.parametrize("verb", ["UPDATE {t} SET source = 'system', actor_id = NULL", "DELETE FROM {t}"])
def test_append_only_trigger(crm, table, verb):
    lead = a_lead(crm)
    LeadEvent.objects.bulk_create([LeadEvent(company=crm["c1"], lead=lead, kind="x", source="system", created_at=timezone.now())])
    LeadStageHistory.objects.bulk_create([LeadStageHistory(company=crm["c1"], lead=lead, board=lead.board, to_stage=lead.stage,
                                                           source="system", created_at=timezone.now())])

    def run():
        with connection.cursor() as cur:
            cur.execute(verb.format(t=table))

    cause = refused(TRIGGER, None, run)
    assert "append-only" in str(cause)
