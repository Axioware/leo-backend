"""
Stage L1b-2: PUT / DELETE leads/{id}/seats/{role}/: the Admin-only seat policy, holder rules,
assign / replace / clear, no-ops, versions, events, visibility, archived / deleted leads, rollback.
"""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership
from apps.leads import editing, seats
from apps.leads.models import Lead, LeadEvent, LeadSeat

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db
ROLES = ["sales", "operations", "tc", "underwriter", "manager"]


def seat_url(s, lead_id, role, company="c1"):
    return reverse("lead-seat", kwargs={"company_id": s[company].pk, "lead_id": lead_id, "role": role})


def put(s, who, lead_id, role, holder, version, company="c1"):
    body = {"expected_version": version, "membership": str(getattr(holder, "pk", holder))}
    return api(s, who).put(seat_url(s, lead_id, role, company), body, format="json")


def clear(s, who, lead_id, role, version, company="c1"):
    url = seat_url(s, lead_id, role, company)
    return api(s, who).delete(f"{url}?expected_version={version}" if version is not None else url)


def holders(lead_id):
    return dict(LeadSeat.objects.filter(lead_id=lead_id).values_list("role", "membership_id"))


@pytest.fixture
def lead(crm):
    s = crm
    s["lead"] = post_lead(s, "admin", first_name="Pat").json()  # no seats, created by admin
    s["owned"] = post_lead(s, "user", first_name="Own", assign_to=str(s["user"].pk)).json()
    s["foreign"] = post_lead(s, "other", "c2", first_name="F", assign_to=str(s["other"].pk)).json()
    return s


@pytest.mark.parametrize("role", ROLES)
def test_admin_assigns_every_role(lead, role):
    s = lead
    res = put(s, "admin", s["lead"]["id"], role, s["user"], 1)
    assert res.status_code == 200, res.json()
    assert res.json()["version"] == 2
    assert [(seat["role"], seat["membership_id"]) for seat in res.json()["seats"]] == [(role, str(s["user"].pk))]
    assert holders(s["lead"]["id"]) == {role: s["user"].pk}
    event = LeadEvent.objects.get(lead_id=s["lead"]["id"], kind="seat_assigned")
    assert event.data == {"role": role, "membership": str(s["user"].pk), "previous": None}
    assert event.actor_id == s["admin"].pk


def test_replace_records_the_previous_holder(lead):
    s = lead
    lead_id = s["owned"]["id"]
    res = put(s, "admin", lead_id, "sales", s["user2"], 1)
    assert res.status_code == 200 and res.json()["version"] == 2
    assert holders(lead_id) == {"sales": s["user2"].pk}
    event = LeadEvent.objects.filter(lead_id=lead_id, kind="seat_assigned").order_by("-created_at").first()
    assert event.data == {"role": "sales", "membership": str(s["user2"].pk), "previous": str(s["user"].pk)}
    assert LeadSeat.objects.filter(lead_id=lead_id).count() == 1


def test_clear_records_the_previous_holder(lead):
    s = lead
    lead_id = s["owned"]["id"]
    res = clear(s, "admin", lead_id, "sales", 1)
    assert res.status_code == 200 and res.json()["version"] == 2 and res.json()["seats"] == []
    event = LeadEvent.objects.get(lead_id=lead_id, kind="seat_cleared")
    assert event.data == {"role": "sales", "previous": str(s["user"].pk)}


def test_no_ops_write_nothing(lead):
    s = lead
    lead_id = s["owned"]["id"]
    before = LeadEvent.objects.filter(lead_id=lead_id).count()
    res = put(s, "admin", lead_id, "sales", s["user"], 1)  # same holder
    assert res.status_code == 200 and res.json()["version"] == 1
    res = clear(s, "admin", lead_id, "tc", 1)  # empty seat
    assert res.status_code == 200 and res.json()["version"] == 1
    assert LeadEvent.objects.filter(lead_id=lead_id).count() == before


def test_one_holder_per_role_and_independent_roles(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert put(s, "admin", lead_id, "manager", s["user"], 1).status_code == 200
    assert put(s, "admin", lead_id, "tc", s["user"], 2).status_code == 200  # one person, two seats
    assert put(s, "admin", lead_id, "manager", s["user2"], 3).status_code == 200  # replaces, not adds
    assert holders(lead_id) == {"manager": s["user2"].pk, "tc": s["user"].pk}


@pytest.mark.parametrize("who", ["user", "ro"])
def test_non_admins_are_refused_and_learn_no_version(lead, who):
    s = lead
    # The owned lead is visible to user (seat) and ro (all scope); a stale version must not leak.
    for res in (put(s, who, s["owned"]["id"], "sales", s["user2"], 99), clear(s, who, s["owned"]["id"], "sales", 99)):
        assert res.status_code == 403, res.json()
        assert res.json()["code"] == "not_authorized" and "current_version" not in res.json()
    assert holders(s["owned"]["id"]) == {"sales": s["user"].pk}


def test_invisible_leads_are_not_found_before_the_policy(lead):
    s = lead
    # user cannot see the admin-created lead without a seat: 404, not 403.
    res = put(s, "user", s["lead"]["id"], "sales", s["user"], 1)
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"
    assert put(s, "admin", s["foreign"]["id"], "sales", s["admin"], 1).status_code == 404
    assert put(s, "other", s["lead"]["id"], "sales", s["other"], 1).status_code == 404
    assert put(s, "admin", "00000000-0000-0000-0000-000000000000", "sales", s["user"], 1).status_code == 404


def test_stale_version_for_an_admin(lead):
    s = lead
    res = put(s, "admin", s["owned"]["id"], "sales", s["user2"], 5)
    assert res.status_code == 409 and res.json()["code"] == "version_conflict" and res.json()["current_version"] == 1
    res = clear(s, "admin", s["owned"]["id"], "sales", 5)
    assert res.status_code == 409 and res.json()["current_version"] == 1
    assert holders(s["owned"]["id"]) == {"sales": s["user"].pk}


def test_invalid_roles_and_bodies(lead):
    s = lead
    lead_id = s["lead"]["id"]
    for role in ("va", "owner", "SALES"):
        res = put(s, "admin", lead_id, role, s["user"], 1)
        assert res.status_code == 400 and res.json()["code"] == "invalid_seat_role", role
    for body in ({"membership": str(s["user"].pk)}, {"expected_version": 1}, {"expected_version": 1, "membership": "x"},
                 {"expected_version": 1, "membership": str(s["user"].pk), "extra": 1}):
        assert api(s, "admin").put(seat_url(s, lead_id, "sales"), body, format="json").status_code == 400, body
    assert clear(s, "admin", lead_id, "sales", None).status_code == 400
    assert Lead.objects.get(pk=lead_id).version == 1


def _holder_refused(s, holder, code):
    res = put(s, "admin", s["lead"]["id"], "sales", holder, 1)
    assert res.status_code == 400 and res.json()["code"] == code, res.json()
    assert holders(s["lead"]["id"]) == {}


def test_holder_rules(lead):
    s = lead
    _holder_refused(s, s["ro"], "seat_holder_read_only")
    _holder_refused(s, s["other"], "seat_holder_not_found")  # another company's member
    _holder_refused(s, "00000000-0000-0000-0000-000000000000", "seat_holder_not_found")
    pending = s["member"](s["c1"], "pending@example.com", "user", status="pending")
    _holder_refused(s, pending, "seat_holder_not_found")
    removed = s["member"](s["c1"], "gone@example.com", "user")
    CompanyMembership.objects.filter(pk=removed.pk).update(status="removed")
    _holder_refused(s, removed, "seat_holder_not_found")
    disabled = s["member"](s["c1"], "off@example.com", "user")
    get_user_model().objects.filter(pk=disabled.user_id).update(is_active=False)
    _holder_refused(s, disabled, "seat_holder_not_found")


def test_creator_attribution_is_unchanged(lead):
    s = lead
    lead_id = s["owned"]["id"]
    put(s, "admin", lead_id, "sales", s["user2"], 1)
    clear(s, "admin", lead_id, "sales", 2)
    assert Lead.objects.get(pk=lead_id).created_by_id == s["user"].pk


def test_visibility_follows_seats(lead):
    s = lead
    lead_id = s["lead"]["id"]

    def visible(who):
        return lead_id in {r["id"] for r in api(s, who).get(leads_url(s)).json()["results"]}

    assert not visible("user2")
    put(s, "admin", lead_id, "operations", s["user2"], 1)
    assert visible("user2") and api(s, "user2").get(lead_url(s, lead_id)).status_code == 200
    clear(s, "admin", lead_id, "operations", 2)
    assert not visible("user2") and api(s, "user2").get(lead_url(s, lead_id)).status_code == 404
    # The creator keeps seeing a lead whose seats are cleared (creator rule, unchanged).
    clear(s, "admin", s["owned"]["id"], "sales", 1)
    assert api(s, "user").get(lead_url(s, s["owned"]["id"])).status_code == 200


def test_archived_leads_can_change_seats_and_deleted_leads_are_not_found(lead):
    s = lead
    Lead.objects.filter(pk=s["lead"]["id"]).update(archived_at=timezone.now())
    assert put(s, "admin", s["lead"]["id"], "sales", s["user"], 1).status_code == 200
    Lead.objects.filter(pk=s["owned"]["id"]).update(deleted_at=timezone.now())
    assert put(s, "admin", s["owned"]["id"], "sales", s["user2"], 1).status_code == 404
    assert clear(s, "admin", s["owned"]["id"], "sales", 1).status_code == 404


def test_suspended_company(lead):
    s = lead
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert put(s, "admin", s["lead"]["id"], "sales", s["user"], 1).status_code == 403
    assert clear(s, "admin", s["owned"]["id"], "sales", 1).status_code == 403


def test_seat_events_appear_in_the_timeline(lead):
    s = lead
    lead_id = s["owned"]["id"]
    put(s, "admin", lead_id, "sales", s["user2"], 1)
    clear(s, "admin", lead_id, "sales", 2)
    url = reverse("lead-activity", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    items = api(s, "admin").get(url).json()["results"]
    assert [i["kind"] for i in items[:2]] == ["seat_cleared", "seat_assigned"]
    assert items[0]["data"] == {"role": "sales", "previous": str(s["user2"].pk)}


@pytest.mark.parametrize("op", ["assign", "replace", "clear"])
def test_failed_event_write_rolls_the_seat_change_back(lead, monkeypatch, op):
    s = lead
    lead_id = s["owned"]["id"]
    monkeypatch.setattr(editing, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    client = api(s, "admin")
    client.raise_request_exception = False
    if op == "clear":
        res = client.delete(f"{seat_url(s, lead_id, 'sales')}?expected_version=1")
    else:
        role, who = ("tc", s["user2"]) if op == "assign" else ("sales", s["user2"])
        res = client.put(seat_url(s, lead_id, role), {"expected_version": 1, "membership": str(who.pk)}, format="json")
    assert res.status_code == 500
    assert holders(lead_id) == {"sales": s["user"].pk} and Lead.objects.get(pk=lead_id).version == 1


def test_a_demoted_actor_is_refused_under_the_lock(lead, monkeypatch):
    """reauthorize re-reads the actor after the lead lock: a demotion in between is honoured."""
    s = lead
    real = seats.reauthorize

    def demote_then_check(company_id, actor_membership_id, **kw):
        CompanyMembership.objects.filter(pk=actor_membership_id).update(access_level="user")
        return real(company_id, actor_membership_id, **kw)

    monkeypatch.setattr(seats, "reauthorize", demote_then_check)
    res = put(s, "admin", s["lead"]["id"], "sales", s["user"], 1)
    assert res.status_code == 403 and "current_version" not in res.json()
    assert holders(s["lead"]["id"]) == {}


def test_the_policy_is_one_function(lead, monkeypatch):
    """Changing who may assign is a change to seats._may_change only."""
    s = lead
    monkeypatch.setattr(seats, "_may_change", lambda level: level in ("admin", "user"))
    assert put(s, "user", s["owned"]["id"], "tc", s["user2"], 1).status_code == 200


def test_creation_seat_rules_are_unchanged(crm):
    s = crm
    res = post_lead(s, "user", first_name="X", assign_to=str(s["user2"].pk))
    assert res.status_code == 201 and res.json()["seats"][0]["role"] == "sales"
