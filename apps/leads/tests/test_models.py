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


# --- L1b-4a.1: LeadContact roles, sides, labels ---------------------------------------------


@pytest.fixture
def linkable(db):
    from apps.accounts.models import Company
    from apps.contacts.models import Contact
    from apps.leads.models import Lead
    from apps.pipelines.defaults import ensure_default_boards
    from apps.pipelines.models import Stage

    company = Company.objects.create(name="Gamma", slug="gamma")
    ensure_default_boards(company)
    stage = Stage.objects.filter(board__company=company).select_related("board").first()
    lead = Lead.objects.create(company=company, number=1, board=stage.board, stage=stage, stage_entered_at="2026-01-01T00:00:00Z")
    return company, lead, Contact.objects.create(company=company, first_name="Pat")


@pytest.mark.parametrize("role", ["co_owner", "representative", "landlord"])
def test_database_refuses_retired_and_unknown_roles(linkable, role):
    from django.db import IntegrityError, transaction

    from apps.leads.models import LeadContact

    company, lead, contact = linkable
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadContact.objects.create(company=company, lead=lead, contact=contact, role=role)


@pytest.mark.parametrize("role,side,ok", [
    ("realtor", "buyer", True), ("title", "seller", True), ("attorney", "both", True), ("realtor", "", True),
    ("buyer", "buyer", False), ("seller", "seller", False), ("realtor", "left", False),
])
def test_database_limits_side_to_realtor_title_and_attorney(linkable, role, side, ok):
    from django.db import IntegrityError, transaction

    from apps.leads.models import LeadContact

    company, lead, contact = linkable
    if ok:
        LeadContact.objects.create(company=company, lead=lead, contact=contact, role=role, side=side)
    else:
        with pytest.raises(IntegrityError), transaction.atomic():
            LeadContact.objects.create(company=company, lead=lead, contact=contact, role=role, side=side)


def test_database_keeps_one_role_per_person_one_primary_and_trimmed_labels(linkable):
    from django.db import IntegrityError, transaction

    from apps.contacts.models import Contact
    from apps.leads.models import LeadContact

    company, lead, contact = linkable
    LeadContact.objects.create(company=company, lead=lead, contact=contact, role="seller", is_primary=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadContact.objects.create(company=company, lead=lead, contact=contact, role="family")
    other = Contact.objects.create(company=company, first_name="Robin")
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadContact.objects.create(company=company, lead=lead, contact=other, role="family", is_primary=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        LeadContact.objects.create(company=company, lead=lead, contact=other, role="family", label=" padded ")
    LeadContact.objects.create(company=company, lead=lead, contact=other, role="seller")  # roles may be shared
