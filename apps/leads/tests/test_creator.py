"""
Stage L1a: creator attribution (``Lead.created_by``), the own-scope rule "holds a seat OR created
it", and the creation-visibility safety net (``lead_would_be_inaccessible``, everything rolled back).
"""

import pytest
from django.core.exceptions import ValidationError

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.contacts.models import Contact, ContactPoint
from apps.leads import scope, services
from apps.leads.models import (
    Lead, LeadContact, LeadCounter, LeadEvent, LeadProperty, LeadSeat, LeadStageHistory, Property,
)

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db

PHONE = "(312) 555-0142"


def counts():
    return tuple(m.objects.count() for m in (
        Lead, Contact, ContactPoint, LeadContact, Property, LeadProperty, LeadSeat, LeadStageHistory, LeadEvent, LeadCounter,
    ))


def ids(res):
    assert res.status_code == 200, res.json()
    return {row["id"] for row in res.json()["results"]}


def test_creator_is_recorded_and_is_not_a_seat(crm):
    res = post_lead(crm, "user", phone=PHONE, street_address="1 Oak")
    assert res.status_code == 201, res.json()
    body = res.json()
    assert body["created_by_id"] == str(crm["user"].pk) and body["seats"] == []
    assert not LeadSeat.objects.exists()  # no automatic Sales seat


def test_own_scope_creator_sees_the_lead_everywhere(crm):
    lead = post_lead(crm, "user", first_name="Mine", phone=PHONE, street_address="1 Oak").json()
    client = api(crm, "user")
    assert client.get(lead_url(crm, lead["id"])).status_code == 200
    assert ids(client.get(leads_url(crm))) == {lead["id"]}
    assert ids(client.get(leads_url(crm), {"q": "Mine"})) == {lead["id"]}
    assert ids(client.get(leads_url(crm), {"q": "3125550142"})) == {lead["id"]}
    assert ids(client.get(leads_url(crm), {"temperature": "none"})) == {lead["id"]}
    # Another own-scope member sees nothing of it.
    other = api(crm, "user2")
    assert other.get(lead_url(crm, lead["id"])).status_code == 404
    assert ids(other.get(leads_url(crm), {"q": "Mine"})) == set()


def test_duplicate_reporting_and_add_property_follow_the_creator_rule(crm):
    lead = post_lead(crm, "user", phone=PHONE).json()
    res = post_lead(crm, "user", phone=PHONE)
    assert res.status_code == 409 and [d["id"] for d in res.json()["duplicates"]] == [lead["id"]]
    res = post_lead(crm, "user2", phone=PHONE)
    assert res.status_code == 409 and res.json()["duplicates"] == []
    res = post_lead(crm, "user", phone=PHONE, street_address="9 Elm", on_duplicate="add_property", duplicate_lead=lead["id"])
    assert res.status_code == 200
    res = post_lead(crm, "user2", phone=PHONE, street_address="9 Elm", on_duplicate="add_property", duplicate_lead=lead["id"])
    assert res.status_code == 404


def test_creator_attribution_survives_seat_changes(crm):
    lead = Lead.objects.get(pk=post_lead(crm, "user", assign_to=str(crm["user2"].pk)).json()["id"])
    assert lead.created_by_id == crm["user"].pk
    LeadSeat.objects.filter(lead=lead).delete()
    LeadSeat.objects.create(lead=lead, role="sales", membership=crm["admin"])
    lead.refresh_from_db()
    assert lead.created_by_id == crm["user"].pk
    assert api(crm, "user").get(lead_url(crm, lead.pk)).status_code == 200  # still own by creation
    assert api(crm, "user2").get(lead_url(crm, lead.pk)).status_code == 404  # lost the seat


def test_the_creator_must_belong_to_the_leads_company(crm):
    lead = Lead.objects.get(pk=post_lead(crm, "admin").json()["id"])
    lead.created_by = crm["other"]
    with pytest.raises(ValidationError) as err:
        lead.save()
    assert err.value.code == "cross_company"


def test_switching_the_creator_rule_off_hides_created_leads(crm, monkeypatch):
    lead = post_lead(crm, "user").json()
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", False)
    assert api(crm, "user").get(lead_url(crm, lead["id"])).status_code == 404


# --- the safety net -------------------------------------------------------------------------


def test_safety_net_refuses_and_rolls_back_everything(crm, monkeypatch):
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", False)  # a future rule under which the creator is not owner
    before = counts()
    res = post_lead(crm, "user", first_name="Pat", last_name="S", phone=PHONE, email="p@example.com",
                    street_address="1 Oak", city="Austin", state="TX", postal_code="78701",
                    vendor=str(crm["c1_vendor"].pk), asking_price="1000")
    assert res.status_code == 400 and res.json()["code"] == "lead_would_be_inaccessible"
    assert counts() == before
    assert not LeadCounter.objects.filter(company=crm["c1"]).exists()  # not even the counter row
    # Assigning someone the creator can then see through the seat rule works.
    assert post_lead(crm, "user", assign_to=str(crm["user"].pk)).status_code == 201
    assert LeadCounter.objects.get(company=crm["c1"]).next_number == 2


def test_safety_net_rollback_keeps_an_existing_counter(crm, monkeypatch):
    post_lead(crm, "admin")
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", False)
    before = counts()
    assert post_lead(crm, "user").json()["code"] == "lead_would_be_inaccessible"
    assert counts() == before and LeadCounter.objects.get(company=crm["c1"]).next_number == 2
    assert post_lead(crm, "admin").json()["number"] == 2  # no number was consumed


def test_safety_net_at_the_service_level(crm, monkeypatch):
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", False)
    member = crm["user"]
    with pytest.raises(services.AccessValidationError) as err:
        services.create_lead(Actor.api(member), crm["c1"].pk, get_effective(member), services.NewLead(first_name="X"))
    assert err.value.code == "lead_would_be_inaccessible" and not Lead.objects.exists()
    # The system actor (intake) has no viewer to protect.
    created = services.create_lead(Actor.system(), crm["c1"].pk, get_effective(crm["admin"]), services.NewLead(first_name="Y"))
    assert created.lead.created_by_id is None
