"""
Stage L1a: GET leads/ and leads/{id}/: central scope, no leaks through detail, search or filters,
tenant isolation, filters, pagination and flat query counts.
"""

import pytest
from django.utils import timezone

from apps.access.models import MembershipPermission
from apps.leads import scope
from apps.leads.models import Lead, LeadSeat
from apps.pipelines.models import Stage

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db


@pytest.fixture
def leads(crm):
    s = crm
    s["mine"] = post_lead(s, "admin", first_name="Mine", phone="(312) 555-0101", street_address="1 Oak St",
                          assign_to=str(s["user"].pk)).json()
    s["theirs"] = post_lead(s, "admin", first_name="Theirs", phone="(312) 555-0102", street_address="2 Elm St",
                            assign_to=str(s["user2"].pk)).json()
    s["open"] = post_lead(s, "admin", first_name="Unassigned", phone="(312) 555-0103", street_address="3 Pine St").json()
    s["foreign"] = post_lead(s, "other", "c2", first_name="Foreign", phone="(312) 555-0104",
                             assign_to=str(s["other"].pk)).json()
    return s


def ids(res):
    assert res.status_code == 200, res.json()
    return {row["id"] for row in res.json()["results"]}


def test_all_scope_sees_every_company_lead(leads):
    s = leads
    assert ids(api(s, "admin").get(leads_url(s))) == {s["mine"]["id"], s["theirs"]["id"], s["open"]["id"]}
    assert ids(api(s, "ro").get(leads_url(s))) == {s["mine"]["id"], s["theirs"]["id"], s["open"]["id"]}


def test_own_scope_sees_only_leads_with_its_seat(leads):
    s = leads
    assert ids(api(s, "user").get(leads_url(s))) == {s["mine"]["id"]}
    assert api(s, "user").get(lead_url(s, s["mine"]["id"])).status_code == 200
    for key in ("theirs", "open"):
        res = api(s, "user").get(lead_url(s, s[key]["id"]))
        assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


def test_scope_override_to_all(leads):
    s = leads
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.scope"], effect="grant", value="all")
    assert len(ids(api(s, "user").get(leads_url(s)))) == 3


def test_search_and_filters_cannot_reach_outside_scope(leads):
    s = leads
    for q in ("Theirs", "555-0102", "3125550102", "2 Elm", "Unassigned", "Pine"):
        assert ids(api(s, "user").get(leads_url(s), {"q": q})) == set(), q
    stage = Stage.objects.get(company=s["c1"], board__key="active_leads", key="new_leads")
    assert ids(api(s, "user").get(leads_url(s), {"stage": str(stage.pk)})) == {s["mine"]["id"]}


def test_search_finds_by_name_phone_address_and_number(leads):
    s = leads
    get = lambda q: ids(api(s, "admin").get(leads_url(s), {"q": q}))  # noqa: E731
    assert get("theirs") == {s["theirs"]["id"]}
    assert get("312.555.0103") == {s["open"]["id"]}
    assert get("pine") == {s["open"]["id"]}
    assert get(str(s["mine"]["number"])) >= {s["mine"]["id"]}
    assert get("Foreign") == set()


def test_tenant_isolation(leads):
    s = leads
    assert api(s, "admin").get(lead_url(s, s["foreign"]["id"])).status_code == 404
    assert api(s, "other").get(leads_url(s)).status_code == 404
    assert api(s, "other").get(lead_url(s, s["mine"]["id"])).status_code == 404
    assert ids(api(s, "other").get(leads_url(s, "c2"))) == {s["foreign"]["id"]}


def test_deleted_leads_disappear_everywhere(leads):
    s = leads
    Lead.objects.filter(pk=s["mine"]["id"]).update(deleted_at=timezone.now())
    assert s["mine"]["id"] not in ids(api(s, "admin").get(leads_url(s)))
    assert api(s, "admin").get(lead_url(s, s["mine"]["id"])).status_code == 404
    assert ids(api(s, "user").get(leads_url(s))) == set()


def test_filters(leads):
    s = leads
    Lead.objects.filter(pk=s["open"]["id"]).update(temperature="hot")
    Lead.objects.filter(pk=s["theirs"]["id"]).update(archived_at=timezone.now())
    admin = api(s, "admin")
    assert ids(admin.get(leads_url(s), {"temperature": "hot"})) == {s["open"]["id"]}
    assert ids(admin.get(leads_url(s), {"temperature": "none"})) == {s["mine"]["id"]}
    assert ids(admin.get(leads_url(s), {"archived": "true"})) == {s["theirs"]["id"]}
    assert len(ids(admin.get(leads_url(s), {"archived": "all"}))) == 3
    for params in ({"board": "nope"}, {"temperature": "lukewarm"}, {"archived": "maybe"}, {"q": "x" * 101}):
        res = admin.get(leads_url(s), params)
        assert res.status_code == 400 and res.json()["code"] == "invalid_filter"


def test_view_permission(leads):
    s = leads
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.view"], effect="deny")
    assert api(s, "user").get(leads_url(s)).status_code == 403
    assert api(s, "user").get(lead_url(s, s["mine"]["id"])).status_code == 403


def test_card_and_detail_shape(leads):
    s = leads
    card = next(r for r in api(s, "admin").get(leads_url(s)).json()["results"] if r["id"] == s["mine"]["id"])
    assert {"id", "number", "board", "stage", "seats"} <= set(card)
    detail = api(s, "admin").get(lead_url(s, s["mine"]["id"]))
    assert detail.status_code == 200 and "no-store" in detail["Cache-Control"]
    body = detail.json()
    assert body["contacts"][0]["contact"]["first_name"] == "Mine" and body["version"] == 1


def test_pagination(crm):
    for i in range(27):
        post_lead(crm, "admin", first_name=f"P{i}")
    first = api(crm, "admin").get(leads_url(crm)).json()
    assert first["count"] == 27 and len(first["results"]) == 25 and first["next"]
    assert len(api(crm, "admin").get(leads_url(crm), {"page": 2}).json()["results"]) == 2


@pytest.mark.parametrize("n", [3, 20])
def test_list_query_count_is_flat(crm, n, django_assert_max_num_queries):
    for i in range(n):
        post_lead(crm, "admin", first_name=f"P{i}", phone=f"(312) 555-{1000 + i}", street_address=f"{i} Oak",
                  assign_to=str(crm["user"].pk))
    with django_assert_max_num_queries(16):
        assert api(crm, "admin").get(leads_url(crm)).status_code == 200


def test_scope_service_is_the_single_rule(crm):
    """visible_leads honours the switch for unassigned leads (pending LEO verification)."""
    lead = post_lead(crm, "admin").json()
    assert not scope.visible_leads(crm["c1"].pk, crm["user"].pk, scope.OWN).filter(pk=lead["id"]).exists()
    try:
        scope.INCLUDE_UNASSIGNED_FOR_OWN = True
        assert scope.visible_leads(crm["c1"].pk, crm["user"].pk, scope.OWN).filter(pk=lead["id"]).exists()
    finally:
        scope.INCLUDE_UNASSIGNED_FOR_OWN = False
    with pytest.raises(ValueError):
        scope.visible_leads(crm["c1"].pk, crm["user"].pk, "team")
    assert LeadSeat.objects.count() == 0
