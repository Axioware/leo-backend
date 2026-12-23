"""Stage L1a: lead integrity at the model level (SQLite; the composite FKs and triggers are PostgreSQL's)."""

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.models import AppendOnlyViolation
from apps.contacts.models import Contact
from apps.leads.models import Lead, LeadContact, LeadEvent, LeadSeat, LeadStageHistory, Property
from apps.pipelines.models import Stage

pytestmark = pytest.mark.django_db


def stage(s, company="c1", board="active_leads", key="new_leads"):
    return Stage.objects.select_related("board").get(company=s[company], board__key=board, key=key)


def make_lead(s, company="c1", number=1, **fields):
    st = stage(s, company)
    return Lead.objects.create(company=s[company], number=number, board=st.board, stage=st, stage_entered_at=timezone.now(), **fields)


def test_stage_must_be_on_the_leads_board(crm):
    st = stage(crm)
    other = stage(crm, board="cold_leads", key="nurture")
    with pytest.raises(ValidationError) as err:
        Lead.objects.create(company=crm["c1"], number=1, board=st.board, stage=other, stage_entered_at=timezone.now())
    assert err.value.code == "stage_not_on_board"
    lead = make_lead(crm)
    lead.stage = other
    with pytest.raises(ValidationError):
        lead.save()


def test_lead_refuses_another_companys_board_stage_and_vendor(crm):
    foreign = stage(crm, "c2")
    with pytest.raises(ValidationError) as err:
        Lead.objects.create(company=crm["c1"], number=1, board=foreign.board, stage=foreign, stage_entered_at=timezone.now())
    assert err.value.code == "cross_company"
    with pytest.raises(ValidationError):
        make_lead(crm, vendor=crm["c2_vendor"])


def test_links_refuse_mixed_companies(crm):
    lead = make_lead(crm)
    foreign_contact = Contact.objects.create(company=crm["c2"], first_name="X")
    with pytest.raises(ValidationError):
        LeadContact.objects.create(lead=lead, contact=foreign_contact, role="seller")
    with pytest.raises(ValidationError):
        LeadSeat.objects.create(lead=lead, role="sales", membership=crm["other"])
    foreign_property = Property.objects.create(company=crm["c2"], street_address="1 Main")
    from apps.leads.models import LeadProperty
    with pytest.raises(ValidationError):
        LeadProperty.objects.create(lead=lead, property=foreign_property)


def test_numbers_are_unique_per_company_and_money_non_negative(crm):
    make_lead(crm, number=7)
    make_lead(crm, "c2", number=7)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_lead(crm, number=7)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_lead(crm, number=8, asking_price=-1)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_lead(crm, number=9, temperature="lukewarm")


def test_one_person_per_seat_and_known_roles(crm):
    lead = make_lead(crm)
    LeadSeat.objects.create(lead=lead, role="sales", membership=crm["user"])
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadSeat.objects.create(lead=lead, role="sales", membership=crm["user2"])
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadSeat.objects.create(lead=lead, role="va", membership=crm["user2"])
    LeadSeat.objects.create(lead=lead, role="operations", membership=crm["user"])


def test_history_and_events_are_append_only(crm):
    lead = make_lead(crm)
    history = LeadStageHistory(lead=lead, board=lead.board, to_stage=lead.stage)
    history.set_actor(Actor.api(crm["admin"]))
    history.save()
    event = LeadEvent(lead=lead, kind="lead_created")
    event.set_actor(Actor.system())
    event.save()
    for row, model in ((history, LeadStageHistory), (event, LeadEvent)):
        with pytest.raises(AppendOnlyViolation):
            row.save()
        with pytest.raises(AppendOnlyViolation):
            model.objects.filter(pk=row.pk).update(company=crm["c1"])
        with pytest.raises(AppendOnlyViolation):
            model.objects.filter(pk=row.pk).delete()


def test_identity_rules_on_events(crm):
    lead = make_lead(crm)
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadEvent.objects.create(lead=lead, kind="x", source="api")  # api needs an actor
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadEvent.objects.create(lead=lead, kind="x", source="system", actor=crm["admin"])
