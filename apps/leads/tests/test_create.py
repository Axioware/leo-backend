"""
Stage L1a: POST leads/: atomic creation, the duplicate-phone flow (open it / add a property), the
Sales seat at creation, validation and permissions.
"""

from unittest import mock

import pytest

from apps.access.models import MembershipPermission
from apps.contacts.models import Contact, ContactPoint
from apps.leads.models import Lead, LeadContact, LeadCounter, LeadEvent, LeadProperty, LeadSeat, LeadStageHistory, Property
from apps.pipelines.models import Stage

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db

FULL = {
    "first_name": "Pat", "last_name": "Seller", "phone": "(312) 555-0142", "email": "pat@example.com",
    "street_address": "12 Oak St", "city": "Austin", "state": "TX", "postal_code": "78701", "asking_price": "250000.00",
}


def counts():
    return tuple(m.objects.count() for m in (Lead, Contact, ContactPoint, LeadContact, Property, LeadProperty, LeadSeat, LeadStageHistory, LeadEvent))


def test_full_creation_in_one_request(crm):
    res = post_lead(crm, "admin", vendor=str(crm["c1_vendor"].pk), assign_to=str(crm["user"].pk), **FULL)
    assert res.status_code == 201, res.json()
    body = res.json()
    lead = Lead.objects.get(pk=body["id"])
    assert lead.number == 1 and lead.board.key == "active_leads" and lead.stage.key == "new_leads"
    assert lead.vendor_id == crm["c1_vendor"].pk and lead.channel_id == crm["c1_vendor"].channel_id
    assert str(lead.asking_price) == "250000.00"
    contact = body["contacts"][0]
    assert contact["is_primary"] and contact["role"] == "seller" and contact["contact"]["kind"] == "seller"
    assert {p["kind"]: p["value"] for p in contact["contact"]["points"]} == {"phone": "(312) 555-0142", "email": "pat@example.com"}
    assert body["properties"][0]["is_primary"] and body["properties"][0]["property"]["street_address"] == "12 Oak St"
    assert [(s["role"], s["membership_id"] if "membership_id" in s else s.get("membership")) for s in body["seats"]][0][0] == "sales"
    assert LeadSeat.objects.get(lead=lead).membership_id == crm["user"].pk
    history = LeadStageHistory.objects.get(lead=lead)
    assert history.from_stage_id is None and history.to_stage_id == lead.stage_id and history.actor_id == crm["admin"].pk
    assert sorted(LeadEvent.objects.filter(lead=lead).values_list("kind", flat=True)) == ["lead_created", "seat_assigned"]
    assert "no-store" in res["Cache-Control"]


def test_only_first_name_is_required(crm):
    res = post_lead(crm, "user")
    assert res.status_code == 201
    lead = Lead.objects.get(pk=res.json()["id"])
    assert not LeadProperty.objects.filter(lead=lead).exists()
    assert not ContactPoint.objects.filter(contact__lead_links__lead=lead).exists()
    res = api(crm, "user").post(leads_url(crm), {"last_name": "X"}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request" and "first_name" in res.json()["fields"]


def test_numbers_increase_per_company(crm):
    assert [post_lead(crm, "admin").json()["number"] for _ in range(3)] == [1, 2, 3]
    assert post_lead(crm, "other", "c2").json()["number"] == 1


@pytest.mark.parametrize("body, code", [
    ({"first_name": "  "}, "invalid_request"),
    ({"first_name": "Pat", "email": "not-an-email"}, "invalid_request"),
    ({"first_name": "Pat", "asking_price": "-5"}, "invalid_request"),
    ({"first_name": "Pat", "stage": "x"}, "unknown_field"),
    ({"first_name": "Pat", "on_duplicate": "add_property"}, "invalid_request"),
    ({"first_name": "Pat", "on_duplicate": "create_anyway", "duplicate_lead": "00000000-0000-0000-0000-000000000000"}, "invalid_request"),
])
def test_invalid_bodies(crm, body, code):
    before = counts()
    res = api(crm, "admin").post(leads_url(crm), body, format="json")
    assert res.status_code == 400 and res.json()["code"] == code
    assert counts() == before


def test_json_only(crm):
    res = api(crm, "admin").post(leads_url(crm), {"first_name": "Pat"})  # multipart
    assert res.status_code == 415


def test_other_companys_vendor_is_refused(crm):
    res = post_lead(crm, "admin", vendor=str(crm["c2_vendor"].pk))
    assert res.status_code == 400 and "vendor" in res.json()["fields"]


def test_inactive_vendor_is_refused(crm):
    crm["c1_vendor"].is_active = False
    crm["c1_vendor"].save()
    res = post_lead(crm, "admin", vendor=str(crm["c1_vendor"].pk))
    assert res.status_code == 400 and res.json()["code"] == "vendor_inactive"


@pytest.mark.parametrize("target, code", [
    ("ro", "seat_holder_read_only"),
    ("other", "seat_holder_not_found"),
    ("pending", "seat_holder_not_found"),
    ("disabled", "seat_holder_not_found"),
])
def test_seat_holder_must_be_an_active_non_read_only_member(crm, target, code):
    crm["pending"] = crm["member"](crm["c1"], "pending@example.com", "user", status="pending")
    crm["disabled"] = crm["member"](crm["c1"], "disabled@example.com", "user")
    crm["disabled"].user.is_active = False
    crm["disabled"].user.save()
    before = counts()
    res = post_lead(crm, "admin", assign_to=str(crm[target].pk), **FULL)
    assert res.status_code == 400 and res.json()["code"] == code
    assert counts() == before


def test_permissions(crm):
    assert post_lead(crm, "ro").status_code == 403
    MembershipPermission.objects.create(membership=crm["user"], permission=crm["catalog"]["leads.create"], effect="deny")
    assert post_lead(crm, "user").status_code == 403
    assert post_lead(crm, "other").status_code == 404  # c1 as a non-member
    assert Lead.objects.count() == 0


def test_missing_intake_stage(crm):
    Stage.objects.filter(company=crm["c1"], board__key="active_leads", key="new_leads").update(key="renamed")
    res = post_lead(crm, "admin")
    assert res.status_code == 400 and res.json()["code"] == "intake_stage_missing"


def test_failure_midway_rolls_everything_back(crm):
    before = counts()
    with mock.patch("apps.leads.services.LeadStageHistory.save", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            post_lead(crm, "admin", **FULL)
    assert counts() == before
    assert not LeadCounter.objects.filter(company=crm["c1"], next_number__gt=1).exists()


# --- duplicates -----------------------------------------------------------------------------


def test_duplicate_phone_creates_nothing_and_shows_the_lead(crm):
    first = post_lead(crm, "admin", **FULL).json()
    before = counts()
    res = post_lead(crm, "admin", first_name="Other", phone="+1 312.555.0142", street_address="9 Elm")
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "duplicate_phone" and [d["id"] for d in body["duplicates"]] == [first["id"]]
    assert counts() == before


def test_unnormalisable_numbers_never_match(crm):
    post_lead(crm, "admin", phone="555-0142")
    assert post_lead(crm, "admin", phone="555-0142").status_code == 201
    post_lead(crm, "admin", phone="312 555 0199 x2")
    assert post_lead(crm, "admin", phone="312 555 0199 x2").status_code == 201


def test_duplicates_are_company_scoped_and_ignore_deleted_leads(crm):
    post_lead(crm, "other", "c2", phone=FULL["phone"])
    assert post_lead(crm, "admin", phone=FULL["phone"]).status_code == 201
    from django.utils import timezone
    Lead.objects.filter(company=crm["c1"]).update(deleted_at=timezone.now())
    assert post_lead(crm, "admin", phone=FULL["phone"]).status_code == 201


def test_out_of_scope_duplicate_is_reported_without_detail(crm):
    post_lead(crm, "admin", phone=FULL["phone"])  # unassigned: not the User's own
    res = post_lead(crm, "user", phone=FULL["phone"])
    assert res.status_code == 409 and res.json()["duplicates"] == []


def test_add_property_to_the_duplicate(crm):
    first = post_lead(crm, "admin", **FULL).json()
    before = Lead.objects.get(pk=first["id"]).version
    res = post_lead(crm, "admin", first_name="Pat", phone="3125550142", street_address="9 Elm", city="Austin",
                    on_duplicate="add_property", duplicate_lead=first["id"])
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["id"] == first["id"] and len(body["properties"]) == 2
    added = next(p for p in body["properties"] if p["property"]["street_address"] == "9 Elm")
    assert not added["is_primary"]
    assert Lead.objects.count() == 1 and Contact.objects.count() == 1
    lead = Lead.objects.get(pk=first["id"])
    assert lead.version == before + 1
    assert LeadEvent.objects.filter(lead=lead, kind="property_added").count() == 1


def test_add_property_becomes_primary_when_the_lead_has_none(crm):
    first = post_lead(crm, "admin", phone=FULL["phone"]).json()
    res = post_lead(crm, "admin", phone=FULL["phone"], street_address="9 Elm", on_duplicate="add_property", duplicate_lead=first["id"])
    assert res.status_code == 200 and res.json()["properties"][0]["is_primary"]


def test_add_property_refusals(crm):
    first = post_lead(crm, "admin", **FULL).json()
    other = post_lead(crm, "admin", phone="(512) 555-0100").json()
    choice = {"on_duplicate": "add_property", "street_address": "9 Elm"}
    # The lead does not have this number.
    res = post_lead(crm, "admin", phone="(512) 555-0100", duplicate_lead=first["id"], **choice)
    assert res.status_code == 400 and res.json()["code"] == "not_a_duplicate"
    res = post_lead(crm, "admin", duplicate_lead=first["id"], **choice)  # no phone
    assert res.json()["code"] == "not_a_duplicate"
    # No address.
    res = post_lead(crm, "admin", phone=FULL["phone"], on_duplicate="add_property", duplicate_lead=first["id"])
    assert res.status_code == 400 and res.json()["code"] == "address_required"
    # Out of scope for the User: reported as not found.
    res = post_lead(crm, "user", phone=FULL["phone"], duplicate_lead=first["id"], **choice)
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    # Another company's lead.
    foreign = post_lead(crm, "other", "c2", phone=FULL["phone"]).json()
    res = post_lead(crm, "admin", phone=FULL["phone"], duplicate_lead=foreign["id"], **choice)
    assert res.status_code == 404
    assert LeadProperty.objects.filter(lead_id=first["id"]).count() == 1
    assert LeadProperty.objects.filter(lead_id=other["id"]).count() == 0


def test_own_scope_member_adds_property_to_own_lead(crm):
    first = post_lead(crm, "admin", assign_to=str(crm["user"].pk), **FULL).json()
    res = post_lead(crm, "user", phone=FULL["phone"], street_address="9 Elm", on_duplicate="add_property", duplicate_lead=first["id"])
    assert res.status_code == 200
    assert lead_url(crm, first["id"])  # still addressable


def test_add_property_needs_leads_edit(crm):
    first = post_lead(crm, "admin", assign_to=str(crm["user"].pk), **FULL).json()
    MembershipPermission.objects.create(membership=crm["user"], permission=crm["catalog"]["leads.edit"], effect="deny")
    res = post_lead(crm, "user", phone=FULL["phone"], street_address="9 Elm", on_duplicate="add_property", duplicate_lead=first["id"])
    assert res.status_code == 403 and res.json()["code"] == "not_authorized"
    assert LeadProperty.objects.filter(lead_id=first["id"]).count() == 1
