"""
Stage L1b-1: PATCH (edit), archive / unarchive and soft DELETE of a lead: permissions, scope,
tenant isolation, expected_version, no-ops, events and rollback.
"""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.access.models import MembershipPermission
from apps.accounts.models import Company
from apps.contacts.models import Contact, ContactPoint
from apps.leads import editing
from apps.leads.models import Lead, LeadContact, LeadEvent, LeadProperty, LeadSeat, LeadStageHistory, Property
from apps.sources.models import Channel, Source, Vendor

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db


def action_url(s, lead_id, name, company="c1"):
    return reverse(name, kwargs={"company_id": s[company].pk, "lead_id": lead_id})


@pytest.fixture
def lead(crm):
    s = crm
    s["lead"] = post_lead(s, "admin", first_name="Pat", phone="(312) 555-0101", street_address="1 Oak St",
                          assign_to=str(s["user"].pk)).json()
    s["open"] = post_lead(s, "admin", first_name="Open", phone="(312) 555-0102").json()
    s["foreign"] = post_lead(s, "other", "c2", first_name="Foreign", assign_to=str(s["other"].pk)).json()
    return s


def patch(s, who, lead_id, company="c1", **body):
    return api(s, who).patch(lead_url(s, lead_id, company), body, format="json")


def events(lead_id, kind):
    return LeadEvent.objects.filter(lead_id=lead_id, kind=kind)


# --- PATCH ------------------------------------------------------------------------------------


def test_edit_changes_fields_bumps_version_and_records_the_diff(lead):
    s = lead
    res = patch(s, "user", s["lead"]["id"], expected_version=1, temperature="hot", asking_price="150000.00")
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["version"] == 2 and body["temperature"] == "hot"
    event = events(s["lead"]["id"], "lead_updated").get()
    assert event.actor_id == s["user"].pk and event.source == "api"
    assert event.data["changes"] == {
        "temperature": {"old": "", "new": "hot"},
        "asking_price": {"old": None, "new": "150000.00"},
    }
    assert Lead.objects.get(pk=s["lead"]["id"]).asking_price == Decimal("150000.00")


def test_no_op_edit_writes_nothing_and_keeps_the_version(lead):
    s = lead
    patch(s, "admin", s["lead"]["id"], expected_version=1, temperature="warm")
    res = patch(s, "admin", s["lead"]["id"], expected_version=2, temperature="warm")
    assert res.status_code == 200 and res.json()["version"] == 2
    res = patch(s, "admin", s["lead"]["id"], expected_version=2)
    assert res.status_code == 200 and res.json()["version"] == 2
    assert events(s["lead"]["id"], "lead_updated").count() == 1


def test_stale_version_is_409_with_the_current_version(lead):
    s = lead
    patch(s, "admin", s["lead"]["id"], expected_version=1, temperature="hot")
    res = patch(s, "admin", s["lead"]["id"], expected_version=1, temperature="cold")
    assert res.status_code == 409
    assert res.json()["code"] == "version_conflict" and res.json()["current_version"] == 2
    assert Lead.objects.get(pk=s["lead"]["id"]).temperature == "hot"


@pytest.mark.parametrize("body", [{}, {"expected_version": 0}, {"expected_version": "x"}])
def test_expected_version_is_required(lead, body):
    res = api(lead, "admin").patch(lead_url(lead, lead["lead"]["id"]), {**body, "temperature": "hot"}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


@pytest.mark.parametrize("field", ["created_by", "number", "board", "stage", "deleted_at", "version", "channel"])
def test_unsupported_fields_are_refused(lead, field):
    res = patch(lead, "admin", lead["lead"]["id"], expected_version=1, **{field: None})
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"
    assert Lead.objects.get(pk=lead["lead"]["id"]).version == 1


def test_created_by_is_never_changed(lead):
    s = lead
    patch(s, "user", s["lead"]["id"], expected_version=1, temperature="hot")
    assert Lead.objects.get(pk=s["lead"]["id"]).created_by_id == s["admin"].pk


def test_invalid_values_are_400(lead):
    s = lead
    for body in ({"temperature": "lukewarm"}, {"arv": "-1"}, {"arv": "1e20"}):
        res = patch(s, "admin", s["lead"]["id"], expected_version=1, **body)
        assert res.status_code == 400 and res.json()["code"] == "invalid_request", body


def test_permissions_and_scope(lead):
    s = lead
    res = patch(s, "ro", s["lead"]["id"], expected_version=1, temperature="hot")
    assert res.status_code == 403
    res = patch(s, "user", s["open"]["id"], expected_version=1, temperature="hot")  # out of scope
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    res = patch(s, "user2", s["lead"]["id"], expected_version=1, temperature="hot")
    assert res.status_code == 404
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    assert patch(s, "user", s["lead"]["id"], expected_version=1, temperature="hot").status_code == 403
    assert Lead.objects.get(pk=s["lead"]["id"]).version == 1


def test_tenant_isolation_and_unknown_ids(lead):
    s = lead
    assert patch(s, "admin", s["foreign"]["id"], expected_version=1, temperature="hot").status_code == 404
    assert patch(s, "other", s["lead"]["id"], expected_version=1, temperature="hot").status_code == 404
    res = patch(s, "admin", "00000000-0000-0000-0000-000000000000", expected_version=1, temperature="hot")
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    assert Lead.objects.get(pk=s["foreign"]["id"]).version == 1


def test_suspended_company_is_403(lead):
    s = lead
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert patch(s, "admin", s["lead"]["id"], expected_version=1, temperature="hot").status_code == 403
    url = action_url(s, s["lead"]["id"], "lead-archive")
    assert api(s, "admin").post(url, {"expected_version": 1}, format="json").status_code == 403


def test_vendor_source_and_channel(lead):
    s = lead
    vendor = s["c1_vendor"]
    other_channel = Channel.objects.create(company=s["c1"], name="Cold Calling")
    vendor2 = Vendor.objects.create(company=s["c1"], channel=other_channel, name="Caller")
    source = Source.objects.create(company=s["c1"], vendor=vendor, name="Mail list A")
    res = patch(s, "admin", s["lead"]["id"], expected_version=1, vendor=str(vendor.pk), source=str(source.pk))
    assert res.status_code == 200, res.json()
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.channel_id == vendor.channel_id and row.source_id == source.pk

    # A source of another vendor is refused; nothing changes.
    res = patch(s, "admin", s["lead"]["id"], expected_version=2, vendor=str(vendor2.pk))
    assert res.status_code == 400 and res.json()["code"] == "source_vendor_mismatch"
    # An unrelated edit keeps the channel even if the vendor's channel changed since.
    Vendor.objects.filter(pk=vendor.pk).update(channel=other_channel)
    patch(s, "admin", s["lead"]["id"], expected_version=2, temperature="cold")
    assert Lead.objects.get(pk=s["lead"]["id"]).channel_id == vendor.channel_id
    # Changing vendor (and clearing the source) re-derives the channel.
    res = patch(s, "admin", s["lead"]["id"], expected_version=3, vendor=str(vendor2.pk), source=None)
    assert res.status_code == 200
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.channel_id == other_channel.pk and row.source_id is None
    diff = events(row.pk, "lead_updated").order_by("-created_at").first().data["changes"]
    assert set(diff) == {"vendor", "source", "channel"}


def test_inactive_and_foreign_vendor_or_source(lead):
    s = lead
    inactive = Vendor.objects.create(company=s["c1"], channel=s["c1_vendor"].channel, name="Old", is_active=False)
    res = patch(s, "admin", s["lead"]["id"], expected_version=1, vendor=str(inactive.pk))
    assert res.status_code == 400 and res.json()["code"] == "vendor_inactive"
    source = Source.objects.create(company=s["c1"], vendor=s["c1_vendor"], name="Gone", is_active=False)
    res = patch(s, "admin", s["lead"]["id"], expected_version=1, vendor=str(s["c1_vendor"].pk), source=str(source.pk))
    assert res.status_code == 400 and res.json()["code"] == "source_inactive"
    res = patch(s, "admin", s["lead"]["id"], expected_version=1, vendor=str(s["c2_vendor"].pk))
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    assert Lead.objects.get(pk=s["lead"]["id"]).version == 1


def test_failed_event_write_rolls_the_edit_back(lead, monkeypatch):
    s = lead

    def boom(*args, **kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(editing, "_event", boom)
    client = api(s, "admin")
    client.raise_request_exception = False
    res = client.patch(lead_url(s, s["lead"]["id"]), {"expected_version": 1, "temperature": "hot"}, format="json")
    assert res.status_code == 500
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.version == 1 and row.temperature == ""


# --- archive / unarchive ----------------------------------------------------------------------


def post_action(s, who, lead_id, name, version, company="c1"):
    return api(s, who).post(action_url(s, lead_id, name, company), {"expected_version": version}, format="json")


def test_archive_and_unarchive(lead):
    s = lead
    lead_id = s["lead"]["id"]
    res = post_action(s, "user", lead_id, "lead-archive", 1)
    assert res.status_code == 200 and res.json()["version"] == 2 and res.json()["archived_at"]
    listed = {r["id"] for r in api(s, "user").get(leads_url(s)).json()["results"]}
    assert lead_id not in listed
    archived = {r["id"] for r in api(s, "user").get(leads_url(s), {"archived": "true"}).json()["results"]}
    assert archived == {lead_id}
    assert api(s, "user").get(lead_url(s, lead_id)).status_code == 200  # detail still reachable

    again = post_action(s, "user", lead_id, "lead-archive", 2)  # no-op
    assert again.status_code == 200 and again.json()["version"] == 2
    res = post_action(s, "user", lead_id, "lead-unarchive", 2)
    assert res.status_code == 200 and res.json()["version"] == 3 and res.json()["archived_at"] is None
    again = post_action(s, "user", lead_id, "lead-unarchive", 3)
    assert again.status_code == 200 and again.json()["version"] == 3
    assert events(lead_id, "lead_archived").count() == 1 and events(lead_id, "lead_unarchived").count() == 1


def test_archive_guards(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert post_action(s, "ro", lead_id, "lead-archive", 1).status_code == 403
    assert post_action(s, "user", s["open"]["id"], "lead-archive", 1).status_code == 404
    assert post_action(s, "admin", s["foreign"]["id"], "lead-archive", 1).status_code == 404
    res = post_action(s, "admin", lead_id, "lead-archive", 7)
    assert res.status_code == 409 and res.json()["current_version"] == 1
    res = api(s, "admin").post(action_url(s, lead_id, "lead-archive"), {}, format="json")
    assert res.status_code == 400
    res = api(s, "admin").post(action_url(s, lead_id, "lead-archive"), {"expected_version": 1, "x": 1}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"
    assert Lead.objects.get(pk=lead_id).archived_at is None


# --- soft delete ------------------------------------------------------------------------------


def delete(s, who, lead_id, version, company="c1"):
    url = lead_url(s, lead_id, company)
    return api(s, who).delete(f"{url}?expected_version={version}" if version is not None else url)


def test_user_cannot_delete_by_default_and_ro_cannot_either(lead):
    s = lead
    assert delete(s, "user", s["lead"]["id"], 1).status_code == 403
    assert delete(s, "ro", s["lead"]["id"], 1).status_code == 403
    assert Lead.objects.get(pk=s["lead"]["id"]).deleted_at is None


def test_soft_delete_keeps_everything_and_hides_the_lead(lead):
    s = lead
    lead_id = s["lead"]["id"]
    before = {
        "contacts": LeadContact.objects.filter(lead_id=lead_id).count(),
        "properties": LeadProperty.objects.filter(lead_id=lead_id).count(),
        "seats": LeadSeat.objects.filter(lead_id=lead_id).count(),
        "history": LeadStageHistory.objects.filter(lead_id=lead_id).count(),
        "rows": (Contact.objects.count(), ContactPoint.objects.count(), Property.objects.count()),
    }
    res = delete(s, "admin", lead_id, 1)
    assert res.status_code == 204
    row = Lead.objects.get(pk=lead_id)
    assert row.deleted_at is not None and row.version == 2
    event = events(lead_id, "lead_deleted").get()
    assert event.actor_id == s["admin"].pk
    assert before == {
        "contacts": LeadContact.objects.filter(lead_id=lead_id).count(),
        "properties": LeadProperty.objects.filter(lead_id=lead_id).count(),
        "seats": LeadSeat.objects.filter(lead_id=lead_id).count(),
        "history": LeadStageHistory.objects.filter(lead_id=lead_id).count(),
        "rows": (Contact.objects.count(), ContactPoint.objects.count(), Property.objects.count()),
    }

    for who in ("admin", "user"):
        client = api(s, who)
        assert client.get(lead_url(s, lead_id)).status_code == 404
        for params in ({}, {"archived": "all"}, {"q": "Pat"}, {"q": "3125550101"}):
            assert lead_id not in {r["id"] for r in client.get(leads_url(s), params).json()["results"]}
        assert client.get(action_url(s, lead_id, "lead-activity")).status_code == 404
    # Every mutation path is closed, and a second delete is 404.
    assert delete(s, "admin", lead_id, 2).status_code == 404
    assert patch(s, "admin", lead_id, expected_version=2, temperature="hot").status_code == 404
    assert post_action(s, "admin", lead_id, "lead-archive", 2).status_code == 404
    # The duplicate check no longer reports it: the same phone creates a new lead.
    res = post_lead(s, "admin", first_name="Again", phone="(312) 555-0101")
    assert res.status_code == 201, res.json()


def test_delete_guards(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert delete(s, "admin", lead_id, None).status_code == 400
    res = delete(s, "admin", lead_id, 5)
    assert res.status_code == 409 and res.json()["code"] == "version_conflict"
    assert delete(s, "admin", s["foreign"]["id"], 1).status_code == 404
    assert delete(s, "other", lead_id, 1).status_code == 404
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.delete"], effect="grant")
    assert delete(s, "user", s["open"]["id"], 1).status_code == 404  # granted, but out of scope
    assert delete(s, "user", lead_id, 1).status_code == 204
    assert Lead.objects.filter(pk=s["open"]["id"], deleted_at__isnull=True).exists()


def test_suspended_company_blocks_move_delete_and_activity(lead):
    s = lead
    from apps.pipelines.models import Stage

    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    target = Stage.objects.get(company=s["c1"], board__key="active_leads", key="discovery")
    body = {"expected_version": 1, "board": str(target.board_id), "stage": str(target.pk)}
    assert api(s, "admin").post(action_url(s, s["lead"]["id"], "lead-move"), body, format="json").status_code == 403
    assert delete(s, "admin", s["lead"]["id"], 1).status_code == 403
    assert api(s, "admin").get(action_url(s, s["lead"]["id"], "lead-activity")).status_code == 403
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert row.version == 1 and row.deleted_at is None and row.stage.key == "new_leads"


@pytest.mark.parametrize("name", ["lead-archive", "delete"])
def test_failed_event_write_rolls_archive_and_delete_back(lead, monkeypatch, name):
    s = lead

    def boom(*args, **kwargs):
        raise RuntimeError("event write failed")

    monkeypatch.setattr(editing, "_event", boom)
    client = api(s, "admin")
    client.raise_request_exception = False
    if name == "delete":
        res = client.delete(f"{lead_url(s, s['lead']['id'])}?expected_version=1")
    else:
        res = client.post(action_url(s, s["lead"]["id"], name), {"expected_version": 1}, format="json")
    assert res.status_code == 500
    row = Lead.objects.get(pk=s["lead"]["id"])
    assert (row.version, row.archived_at, row.deleted_at) == (1, None, None)
    assert not LeadEvent.objects.filter(lead=row, kind__in=["lead_archived", "lead_deleted"]).exists()
