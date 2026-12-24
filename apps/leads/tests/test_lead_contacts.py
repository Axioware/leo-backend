"""
Stage L1b-4a.1: the people on a deal and the shared person.

GET / POST leads/{id}/contacts/, PATCH / DELETE leads/{id}/contacts/{link}/,
PATCH leads/{id}/contacts/{link}/person/.

Roles and sides, the primary-contact rules, removal keeping the person, person-level editing through
a visible deal (also when the person is on deals the member cannot see), Read Only, scope, tenancy,
versions (lead vs person), no-ops, events, rollback and query counts.
"""

import json

import pytest
from django.urls import reverse

from apps.contacts.models import Contact
from apps.leads import constants as c
from apps.leads import contacts
from apps.leads.models import Lead, LeadContact, LeadEvent

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db


def contacts_url(s, lead_id, company="c1"):
    return reverse("lead-contacts", kwargs={"company_id": s[company].pk, "lead_id": lead_id})


def contact_url(s, lead_id, link_id, company="c1"):
    return reverse("lead-contact", kwargs={"company_id": s[company].pk, "lead_id": lead_id, "link_id": link_id})


def person_url(s, lead_id, link_id, company="c1"):
    return reverse("lead-contact-person", kwargs={"company_id": s[company].pk, "lead_id": lead_id, "link_id": link_id})


def version(lead_id):
    return Lead.objects.get(pk=lead_id).version


def add_person(s, who, lead_id, role="family", expected=None, **person):
    person.setdefault("first_name", "Robin")
    body = {"expected_version": expected or version(lead_id), "role": role, "person": person}
    return api(s, who).post(contacts_url(s, lead_id), body, format="json")


def link_person(s, who, lead_id, contact_id, role="family", **extra):
    body = {"expected_version": version(lead_id), "role": role, "contact": str(contact_id), **extra}
    return api(s, who).post(contacts_url(s, lead_id), body, format="json")


def patch_link(s, who, lead_id, link_id, **changes):
    changes.setdefault("expected_version", version(lead_id))
    return api(s, who).patch(contact_url(s, lead_id, link_id), changes, format="json")


def remove(s, who, lead_id, link_id, expected=None):
    url = f"{contact_url(s, lead_id, link_id)}?expected_version={expected or version(lead_id)}"
    return api(s, who).delete(url)


def patch_person(s, who, lead_id, link_id, expected=None, **changes):
    link = LeadContact.objects.get(pk=link_id)
    changes["expected_contact_version"] = expected or Contact.objects.get(pk=link.contact_id).version
    return api(s, who).patch(person_url(s, lead_id, link_id), changes, format="json")


def link_of(res, contact_id=None, role=None):
    rows = res.json()["contacts"]
    return next(r for r in rows if (contact_id is None or r["contact"]["id"] == str(contact_id)) and (role is None or r["role"] == role))


def kinds(lead_id):
    return list(LeadEvent.objects.filter(lead_id=lead_id).order_by("created_at", "id").values_list("kind", flat=True))


@pytest.fixture
def deal(crm):
    s = crm
    # user holds the Sales seat (own scope sees it); user2 cannot see it.
    s["lead"] = post_lead(s, "admin", first_name="Pat", last_name="Seller", assign_to=str(s["user"].pk)).json()
    s["lead_id"] = s["lead"]["id"]
    s["seller_link"] = LeadContact.objects.get(lead_id=s["lead_id"])
    return s


# --- reading --------------------------------------------------------------------------------


def test_list_shows_the_primary_seller_with_deal_and_person_fields(deal):
    s = deal
    res = api(s, "user").get(contacts_url(s, s["lead_id"]))
    assert res.status_code == 200 and "no-store" in res["Cache-Control"]
    body = res.json()
    assert body["lead_version"] == version(s["lead_id"])
    [row] = body["contacts"]
    assert row["role"] == "seller" and row["is_primary"] is True and row["side"] == "" and row["label"] == ""
    assert row["position"] == 0
    assert row["contact"]["first_name"] == "Pat" and row["contact"]["version"] == 1 and row["contact"]["kind"] == "seller"
    assert set(row["contact"]) == {"id", "version", "kind", "first_name", "last_name", "company_name", "notes", "points"}


def test_read_only_can_read_but_out_of_scope_and_other_company_cannot(deal):
    s = deal
    assert api(s, "ro").get(contacts_url(s, s["lead_id"])).status_code == 200
    hidden = api(s, "user2").get(contacts_url(s, s["lead_id"]))
    assert hidden.status_code == 404 and hidden.json()["code"] == "lead_not_found"
    assert api(s, "other").get(contacts_url(s, s["lead_id"])).status_code == 404
    assert api(s, "other").get(contacts_url(s, s["lead_id"], company="c2")).json()["code"] == "lead_not_found"


def test_lead_detail_carries_side_label_position_and_person_version(deal):
    s = deal
    api(s, "admin").post(contacts_url(s, s["lead_id"]), {
        "expected_version": version(s["lead_id"]), "role": "realtor", "side": "seller", "label": "Listing agent",
        "person": {"first_name": "Ana"},
    }, format="json")
    res = api(s, "user").get(reverse("lead-detail", kwargs={"company_id": s["c1"].pk, "lead_id": s["lead_id"]}))
    realtor = next(r for r in res.json()["contacts"] if r["role"] == "realtor")
    assert realtor["side"] == "seller" and realtor["label"] == "Listing agent" and realtor["position"] == 1
    assert realtor["contact"]["version"] == 1 and realtor["contact"]["kind"] == "realtor"


# --- roles, sides, labels, names ------------------------------------------------------------


@pytest.mark.parametrize("role", c.CONTACT_ROLE_VALUES)
def test_every_leo_role_can_be_added(deal, role):
    s = deal
    res = add_person(s, "user", s["lead_id"], role=role, first_name=f"P-{role}")
    assert res.status_code == 201, res.json()
    row = link_of(res, role=role) if role != "seller" else next(r for r in res.json()["contacts"] if r["contact"]["first_name"] == "P-seller")
    assert row["contact"]["kind"] == contacts.KIND_FOR_ROLE[role]


@pytest.mark.parametrize("role", ["co_owner", "representative", "landlord", ""])
def test_retired_and_unknown_roles_are_refused(deal, role):
    s = deal
    res = add_person(s, "user", s["lead_id"], role=role)
    assert res.status_code == 400 and res.json()["code"] == "invalid_request" and "role" in res.json()["fields"]
    assert LeadContact.objects.filter(lead_id=s["lead_id"]).count() == 1


def test_seller_and_dispo_role_sets_are_the_researched_ones():
    assert [v for v, _ in c.SELLER_CONTACT_ROLES] == ["seller", "family"]
    assert [v for v, _ in c.DISPO_DATABASE_ROLES] == [
        "realtor", "title", "buyer", "attorney", "photographer", "repairs", "jv", "other",
    ]
    assert c.LEGACY_CONTACT_ROLES == {"co_owner": "family", "representative": "other"}


@pytest.mark.parametrize("role", ["realtor", "title", "attorney"])
@pytest.mark.parametrize("side", ["buyer", "seller", "both"])
def test_side_is_allowed_for_realtor_title_and_attorney(deal, role, side):
    s = deal
    res = api(s, "user").post(
        contacts_url(s, s["lead_id"]),
        {"expected_version": version(s["lead_id"]), "role": role, "side": side, "person": {"first_name": "Sam"}},
        format="json",
    )
    assert res.status_code == 201
    assert link_of(res, role=role)["side"] == side


@pytest.mark.parametrize("role", ["seller", "family", "buyer", "photographer", "repairs", "jv", "other"])
def test_side_is_refused_for_other_roles(deal, role):
    s = deal
    res = api(s, "user").post(
        contacts_url(s, s["lead_id"]),
        {"expected_version": version(s["lead_id"]), "role": role, "side": "buyer", "person": {"first_name": "Sam"}},
        format="json",
    )
    assert res.status_code == 400 and res.json()["code"] == "side_not_allowed"


def test_unknown_side_value_and_long_label_are_invalid(deal):
    s = deal
    lid = s["lead_id"]
    bad_side = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "realtor",
                                                          "side": "left", "person": {"first_name": "A"}}, format="json")
    assert bad_side.status_code == 400 and "side" in bad_side.json()["fields"]
    long_label = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "realtor",
                                                            "label": "x" * 61, "person": {"first_name": "A"}}, format="json")
    assert long_label.status_code == 400 and "label" in long_label.json()["fields"]
    trimmed = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "realtor",
                                                         "label": "  Listing agent ", "person": {"first_name": "A"}}, format="json")
    assert link_of(trimmed, role="realtor")["label"] == "Listing agent"


@pytest.mark.parametrize("person", [{"first_name": "Robin"}, {"first_name": "", "last_name": "Lee"}, {"first_name": "Robin", "last_name": "Lee"}])
def test_first_name_only_last_name_only_or_both(deal, person):
    s = deal
    res = add_person(s, "user", s["lead_id"], **person)
    assert res.status_code == 201
    created = Contact.objects.exclude(pk=s["seller_link"].contact_id).get()
    assert (created.first_name, created.last_name) == (person.get("first_name", ""), person.get("last_name", ""))


@pytest.mark.parametrize("person", [
    {"first_name": "", "last_name": ""},
    {"first_name": "   ", "last_name": " "},
    {"first_name": "", "company_name": "Acme Title", "kind": "title_company"},  # API: a name is required
])
def test_a_new_person_needs_a_first_or_last_name(deal, person):
    s = deal
    res = add_person(s, "user", s["lead_id"], role="title", **person)
    assert res.status_code == 400 and res.json()["code"] == "name_required"
    assert Contact.objects.count() == 1


def test_explicit_kind_overrides_the_role_default(deal):
    s = deal
    res = add_person(s, "user", s["lead_id"], role="other", kind="spam", first_name="Spammy")
    assert link_of(res, role="other")["contact"]["kind"] == "spam"


def test_unknown_fields_are_rejected_at_both_levels(deal):
    s = deal
    lid = s["lead_id"]
    top = api(s, "user").post(contacts_url(s, lid), {"expected_version": 1, "role": "family", "person": {"first_name": "A"},
                                                     "is_primary": True}, format="json")
    assert top.status_code == 400 and top.json()["code"] == "unknown_field"
    nested = add_person(s, "user", lid, phone="3125550142")
    assert nested.status_code == 400 and nested.json()["code"] == "unknown_field" and "person.phone" in nested.json()["detail"]
    patch = patch_link(s, "user", lid, s["seller_link"].pk, contact="x")
    assert patch.json()["code"] == "unknown_field"
    person = patch_person(s, "user", lid, s["seller_link"].pk, version=9)
    assert person.json()["code"] == "unknown_field"


def test_contact_and_person_together_or_neither_are_invalid(deal):
    s = deal
    lid = s["lead_id"]
    both = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "family",
                                                      "contact": str(s["seller_link"].contact_id), "person": {"first_name": "A"}}, format="json")
    neither = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "family"}, format="json")
    assert both.status_code == neither.status_code == 400
    assert both.json()["code"] == neither.json()["code"] == "invalid_request"


# --- one role per person, shared roles, existing people -------------------------------------


def test_several_people_may_share_a_role(deal):
    s = deal
    add_person(s, "user", s["lead_id"], role="buyer", first_name="B1")
    res = add_person(s, "user", s["lead_id"], role="buyer", first_name="B2")
    assert res.status_code == 201
    assert [r["contact"]["first_name"] for r in res.json()["contacts"] if r["role"] == "buyer"] == ["B1", "B2"]


def test_a_person_cannot_hold_two_roles_on_one_deal(deal):
    s = deal
    res = link_person(s, "user", s["lead_id"], s["seller_link"].contact_id, role="family")
    assert res.status_code == 409 and res.json()["code"] == "contact_already_on_lead"
    assert LeadContact.objects.filter(lead_id=s["lead_id"]).count() == 1


def test_an_existing_person_is_linked_without_being_copied(deal):
    s = deal
    other = post_lead(s, "admin", first_name="Second", assign_to=str(s["user"].pk)).json()
    person = s["seller_link"].contact_id
    res = link_person(s, "user", other["id"], person, role="family", label="Co-owner")
    assert res.status_code == 201
    assert Contact.objects.filter(pk=person).count() == 1
    assert LeadContact.objects.filter(contact_id=person).count() == 2
    row = link_of(res, contact_id=person)
    assert row["role"] == "family" and row["label"] == "Co-owner" and row["is_primary"] is False


def test_linking_another_companys_or_a_deleted_person_is_not_found(deal):
    s = deal
    foreign = Contact.objects.create(company=s["c2"], first_name="Foreign")
    res = link_person(s, "user", s["lead_id"], foreign.pk)
    assert res.status_code == 404 and res.json()["code"] == "contact_not_found"
    gone = Contact.objects.create(company=s["c1"], first_name="Gone")
    Contact.objects.filter(pk=gone.pk).update(deleted_at="2026-01-01T00:00:00Z")
    assert link_person(s, "user", s["lead_id"], gone.pk).json()["code"] == "contact_not_found"
    assert link_person(s, "user", s["lead_id"], "00000000-0000-0000-0000-000000000000").json()["code"] == "contact_not_found"


# --- primary contact ------------------------------------------------------------------------


def test_lead_creation_makes_the_seller_primary_and_a_second_seller_is_not(deal):
    s = deal
    res = add_person(s, "user", s["lead_id"], role="seller", first_name="Second seller")
    rows = res.json()["contacts"]
    assert [r["is_primary"] for r in rows] == [True, False]
    assert rows[0]["contact"]["id"] == str(s["seller_link"].contact_id)


def test_on_a_deal_without_primary_the_first_seller_added_becomes_primary(deal):
    s = deal
    LeadContact.objects.filter(pk=s["seller_link"].pk).update(is_primary=False, role="family")  # a legacy deal
    realtor = add_person(s, "user", s["lead_id"], role="realtor", first_name="Ana")
    assert not any(r["is_primary"] for r in realtor.json()["contacts"])  # other roles never automatically
    seller = add_person(s, "user", s["lead_id"], role="seller", first_name="New seller")
    assert link_of(seller, role="seller")["is_primary"] is True
    assert LeadContact.objects.filter(lead_id=s["lead_id"], is_primary=True).count() == 1


def test_legacy_deal_without_primary_is_not_given_one_by_reads_or_other_edits(deal):
    s = deal
    LeadContact.objects.filter(pk=s["seller_link"].pk).update(is_primary=False)
    api(s, "user").get(contacts_url(s, s["lead_id"]))
    patch_link(s, "user", s["lead_id"], s["seller_link"].pk, label="Owner")
    assert not LeadContact.objects.filter(lead_id=s["lead_id"], is_primary=True).exists()


@pytest.mark.parametrize("role", ["realtor", "buyer", "title", "family", "other"])
def test_any_role_can_become_primary_and_the_swap_keeps_both_roles(deal, role):
    s = deal
    lid = s["lead_id"]
    added = add_person(s, "user", lid, role=role, first_name="New primary")
    link_id = link_of(added, role=role)["id"]
    before = version(lid)
    res = patch_link(s, "user", lid, link_id, is_primary=True)
    assert res.status_code == 200
    rows = {r["id"]: r for r in res.json()["contacts"]}
    assert rows[link_id]["is_primary"] is True and rows[link_id]["role"] == role
    assert rows[str(s["seller_link"].pk)]["is_primary"] is False and rows[str(s["seller_link"].pk)]["role"] == "seller"
    assert res.json()["contacts"][0]["id"] == link_id  # primary first
    assert version(lid) == before + 1
    event = LeadEvent.objects.filter(lead_id=lid, kind="primary_contact_changed").get()
    assert event.data == {"link": link_id, "contact": rows[link_id]["contact"]["id"],
                          "previous_link": str(s["seller_link"].pk), "previous_contact": str(s["seller_link"].contact_id)}


def test_making_the_current_primary_primary_again_is_a_no_op(deal):
    s = deal
    before, events = version(s["lead_id"]), kinds(s["lead_id"])
    res = patch_link(s, "user", s["lead_id"], s["seller_link"].pk, is_primary=True)
    assert res.status_code == 200 and version(s["lead_id"]) == before and kinds(s["lead_id"]) == events


def test_the_primary_cannot_be_unset_only_replaced(deal):
    s = deal
    res = patch_link(s, "user", s["lead_id"], s["seller_link"].pk, is_primary=False)
    assert res.status_code == 400 and res.json()["code"] == "cannot_unset_primary"
    assert LeadContact.objects.get(pk=s["seller_link"].pk).is_primary is True
    # A non-primary sent is_primary=false: nothing to change.
    other = link_of(add_person(s, "user", s["lead_id"], first_name="X"), role="family")["id"]
    assert patch_link(s, "user", s["lead_id"], other, is_primary=False).status_code == 200


def test_the_primary_cannot_be_removed_until_replaced_then_it_can(deal):
    s = deal
    lid = s["lead_id"]
    refused = remove(s, "user", lid, s["seller_link"].pk)
    assert refused.status_code == 409 and refused.json()["code"] == "primary_contact_locked"
    realtor = link_of(add_person(s, "user", lid, role="realtor", first_name="Ana"), role="realtor")["id"]
    patch_link(s, "user", lid, realtor, is_primary=True)
    res = remove(s, "user", lid, s["seller_link"].pk)
    assert res.status_code == 200
    assert [r["id"] for r in res.json()["contacts"]] == [realtor]
    # The person stays, with their history: only the link is gone.
    assert Contact.objects.filter(pk=s["seller_link"].contact_id, deleted_at__isnull=True).exists()
    event = LeadEvent.objects.get(lead_id=lid, kind="contact_removed")
    assert event.data == {"link": str(s["seller_link"].pk), "contact": str(s["seller_link"].contact_id), "role": "seller"}


def test_removing_a_person_from_one_deal_keeps_them_on_the_others(deal):
    s = deal
    other = post_lead(s, "admin", first_name="Second", assign_to=str(s["user"].pk)).json()
    person = Contact.objects.create(company=s["c1"], first_name="Shared")
    link_a = link_of(link_person(s, "user", s["lead_id"], person.pk), contact_id=person.pk)["id"]
    link_person(s, "user", other["id"], person.pk)
    assert remove(s, "user", s["lead_id"], link_a).status_code == 200
    assert LeadContact.objects.filter(contact=person, lead_id=other["id"]).exists()
    assert Contact.objects.filter(pk=person.pk).exists()


def test_removing_from_the_wrong_lead_is_not_found(deal):
    s = deal
    other = post_lead(s, "admin", first_name="Second", assign_to=str(s["user"].pk)).json()
    other_link = LeadContact.objects.get(lead_id=other["id"]).pk
    res = remove(s, "user", s["lead_id"], other_link)
    assert res.status_code == 404 and res.json()["code"] == "contact_link_not_found"
    assert patch_link(s, "user", s["lead_id"], other_link, label="x").json()["code"] == "contact_link_not_found"


# --- deal-level edits -----------------------------------------------------------------------


def test_role_side_and_label_change_with_one_event_and_one_version_step(deal):
    s = deal
    lid = s["lead_id"]
    link_id = link_of(add_person(s, "user", lid, role="buyer", first_name="Ana"), role="buyer")["id"]
    before = version(lid)
    res = patch_link(s, "user", lid, link_id, role="realtor", side="both", label="Buyer's agent")
    assert res.status_code == 200
    row = next(r for r in res.json()["contacts"] if r["id"] == link_id)
    assert (row["role"], row["side"], row["label"]) == ("realtor", "both", "Buyer's agent")
    assert version(lid) == before + 1 and res.json()["lead_version"] == before + 1
    event = LeadEvent.objects.filter(lead_id=lid, kind="contact_link_updated").get()
    assert event.data["changes"] == {"role": {"old": "buyer", "new": "realtor"}, "side": {"old": "", "new": "both"}}
    assert event.data["label_changed"] is True and "Buyer's agent" not in json.dumps(event.data)


def test_unchanged_values_change_nothing(deal):
    s = deal
    before, events = version(s["lead_id"]), kinds(s["lead_id"])
    res = patch_link(s, "user", s["lead_id"], s["seller_link"].pk, role="seller", label="")
    assert res.status_code == 200 and version(s["lead_id"]) == before and kinds(s["lead_id"]) == events


def test_a_role_without_side_needs_the_side_cleared(deal):
    s = deal
    lid = s["lead_id"]
    res = api(s, "user").post(contacts_url(s, lid), {"expected_version": version(lid), "role": "realtor", "side": "seller",
                                                     "person": {"first_name": "Ana"}}, format="json")
    link_id = link_of(res, role="realtor")["id"]
    refused = patch_link(s, "user", lid, link_id, role="buyer")
    assert refused.status_code == 400 and refused.json()["code"] == "side_not_allowed"
    assert LeadContact.objects.get(pk=link_id).role == "realtor"
    assert patch_link(s, "user", lid, link_id, role="buyer", side="").status_code == 200
    assert patch_link(s, "user", lid, link_id, side="buyer").json()["code"] == "side_not_allowed"


def test_empty_patch_is_invalid(deal):
    s = deal
    res = patch_link(s, "user", s["lead_id"], s["seller_link"].pk)
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


@pytest.mark.parametrize("op", ["add", "patch", "delete"])
def test_stale_lead_version_is_a_conflict_and_changes_nothing(deal, op):
    s = deal
    lid = s["lead_id"]
    extra = link_of(add_person(s, "user", lid, first_name="X"), role="family")["id"]
    current = version(lid)
    links = list(LeadContact.objects.order_by("id").values_list("id", "role", "label", "is_primary"))
    if op == "add":
        res = add_person(s, "user", lid, expected=current - 1)
    elif op == "patch":
        res = patch_link(s, "user", lid, extra, label="Late", expected_version=current - 1)
    else:
        res = remove(s, "user", lid, extra, expected=current - 1)
    assert res.status_code == 409 and res.json() == {
        "detail": res.json()["detail"], "code": "version_conflict", "current_version": current,
    }
    assert list(LeadContact.objects.order_by("id").values_list("id", "role", "label", "is_primary")) == links


def test_archived_deals_accept_contact_changes_and_deleted_ones_are_not_found(deal):
    s = deal
    lid = s["lead_id"]
    Lead.objects.filter(pk=lid).update(archived_at="2026-01-01T00:00:00Z")
    assert add_person(s, "user", lid).status_code == 201
    Lead.objects.filter(pk=lid).update(deleted_at="2026-01-02T00:00:00Z")
    assert add_person(s, "admin", lid).json()["code"] == "lead_not_found"
    assert api(s, "admin").get(contacts_url(s, lid)).status_code == 404


# --- permissions ----------------------------------------------------------------------------


def test_read_only_cannot_change_anything(deal):
    s = deal
    lid, link = s["lead_id"], s["seller_link"].pk
    for res in (
        add_person(s, "ro", lid),
        patch_link(s, "ro", lid, link, label="x"),
        remove(s, "ro", lid, link),
        patch_person(s, "ro", lid, link, first_name="Hacked"),
    ):
        assert res.status_code == 403
    assert Contact.objects.get(pk=s["seller_link"].contact_id).first_name == "Pat"
    assert kinds(lid) == ["lead_created", "seat_assigned"]


def test_services_refuse_read_only_even_if_called_directly(deal):
    from apps.access.actors import Actor
    from apps.access.exceptions import AccessDenied
    from apps.access.resolver import get_effective

    s = deal
    ro = s["ro"]
    with pytest.raises(AccessDenied):
        contacts.update_person(Actor.api(ro), s["c1"].pk, get_effective(ro), s["lead_id"], s["seller_link"].pk, 1,
                               {"first_name": "X"})
    with pytest.raises(AccessDenied):
        contacts.add_contact(Actor.api(ro), s["c1"].pk, get_effective(ro), s["lead_id"], 1, role="family",
                             person={"first_name": "X"})


def test_out_of_scope_user_cannot_change_contacts_on_a_hidden_deal(deal):
    s = deal
    lid, link = s["lead_id"], s["seller_link"].pk
    for res in (add_person(s, "user2", lid), patch_link(s, "user2", lid, link, label="x"),
                remove(s, "user2", lid, link), patch_person(s, "user2", lid, link, first_name="X")):
        assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


def test_other_company_member_cannot_reach_the_deal(deal):
    s = deal
    lid, link = s["lead_id"], s["seller_link"].pk
    assert add_person(s, "other", lid).status_code == 404
    res = api(s, "other").patch(person_url(s, lid, link, company="c2"),
                                {"expected_contact_version": 1, "first_name": "X"}, format="json")
    assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


# --- the shared person ----------------------------------------------------------------------


@pytest.fixture
def shared(deal):
    """The deal's seller is also on a second deal the User cannot see (user2 holds its seat)."""
    s = deal
    s["hidden"] = post_lead(s, "admin", first_name="Hidden", assign_to=str(s["user2"].pk)).json()
    s["person"] = s["seller_link"].contact_id
    res = link_person(s, "admin", s["hidden"]["id"], s["person"], role="seller")
    s["hidden_link"] = link_of(res, contact_id=s["person"])["id"]
    return s


def test_restricted_user_edits_a_shared_person_without_seeing_the_hidden_deal(shared):
    s = shared
    hidden_id = s["hidden"]["id"]
    hidden_version, hidden_events = version(hidden_id), kinds(hidden_id)
    visible_version = version(s["lead_id"])
    res = patch_person(s, "user", s["lead_id"], s["seller_link"].pk, first_name="Patricia", notes="Prefers texts")
    assert res.status_code == 200
    person = res.json()
    assert person["first_name"] == "Patricia" and person["notes"] == "Prefers texts" and person["version"] == 2
    text = res.content.decode()
    assert hidden_id not in text and s["hidden_link"] not in text  # nothing about the other deal
    assert set(person) == {"id", "version", "kind", "first_name", "last_name", "company_name", "notes", "points"}
    # The change is the shared person's: the hidden deal shows it, but nothing was written to it.
    seen = api(s, "user2").get(contacts_url(s, hidden_id)).json()["contacts"]
    assert next(r for r in seen if r["contact"]["id"] == str(s["person"]))["contact"]["first_name"] == "Patricia"
    assert kinds(hidden_id) == hidden_events and version(hidden_id) == hidden_version
    assert version(s["lead_id"]) == visible_version  # no lead version moves for a person edit
    event = LeadEvent.objects.get(lead_id=s["lead_id"], kind="contact_updated")
    assert event.data == {"link": str(s["seller_link"].pk), "contact": str(s["person"]), "fields": ["first_name", "notes"]}
    assert "Patricia" not in json.dumps(event.data)


def test_the_hidden_deal_cannot_be_used_as_the_entry_point(shared):
    s = shared
    via_hidden = patch_person(s, "user", s["hidden"]["id"], s["hidden_link"], first_name="X")
    assert via_hidden.status_code == 404 and via_hidden.json()["code"] == "lead_not_found"
    # Nor can the hidden deal's link be combined with the visible deal.
    mixed = patch_person(s, "user", s["lead_id"], s["hidden_link"], first_name="X")
    assert mixed.status_code == 404 and mixed.json()["code"] == "contact_link_not_found"
    assert Contact.objects.get(pk=s["person"]).first_name == "Pat"


def test_person_errors_reveal_nothing_about_other_deals(shared):
    s = shared
    stale = patch_person(s, "user", s["lead_id"], s["seller_link"].pk, expected=7, first_name="X")
    assert stale.status_code == 409 and stale.json()["code"] == "contact_version_conflict"
    assert stale.json()["current_version"] == 1
    assert s["hidden"]["id"] not in stale.content.decode()


def test_person_version_increments_only_on_real_changes(shared):
    s = shared
    lid, link = s["lead_id"], s["seller_link"].pk
    events = kinds(lid)
    same = patch_person(s, "user", lid, link, first_name="Pat", last_name="Seller")
    assert same.status_code == 200 and same.json()["version"] == 1 and kinds(lid) == events
    changed = patch_person(s, "user", lid, link, last_name="Smith")
    assert changed.json()["version"] == 2
    again = patch_person(s, "user", lid, link, last_name="Smith")
    assert again.json()["version"] == 2


def test_stale_person_version_changes_nothing(shared):
    s = shared
    lid, link = s["lead_id"], s["seller_link"].pk
    patch_person(s, "user", lid, link, first_name="First")
    res = patch_person(s, "admin", lid, link, expected=1, first_name="Second")
    assert res.status_code == 409 and res.json()["current_version"] == 2
    assert Contact.objects.get(pk=s["person"]).first_name == "First"


def test_person_naming_rule_on_edit(deal):
    s = deal
    lid, link = s["lead_id"], s["seller_link"].pk
    cleared = patch_person(s, "user", lid, link, first_name="", last_name="")
    assert cleared.status_code == 400 and cleared.json()["code"] == "name_required"
    assert patch_person(s, "user", lid, link, first_name="", last_name="Only").status_code == 200
    # An organisation-only record is valid for Title co. / Attorney only.
    org = patch_person(s, "user", lid, link, last_name="", company_name="Acme Title", kind="title_company")
    assert org.status_code == 200 and org.json()["kind"] == "title_company"
    back = patch_person(s, "user", lid, link, kind="buyer")
    assert back.status_code == 400 and back.json()["code"] == "name_required"


def test_person_patch_validates_fields(deal):
    s = deal
    lid, link = s["lead_id"], s["seller_link"].pk
    assert patch_person(s, "user", lid, link, kind="landlord").json()["fields"].keys() == {"kind"}
    assert patch_person(s, "user", lid, link, first_name=5).json()["code"] == "invalid_request"
    empty = api(s, "user").patch(person_url(s, lid, link), {"expected_contact_version": 1}, format="json")
    assert empty.status_code == 400 and empty.json()["code"] == "invalid_request"


def test_person_edit_does_not_touch_deal_level_fields(shared):
    s = shared
    before = list(LeadContact.objects.order_by("id").values_list("id", "role", "side", "label", "is_primary", "position"))
    patch_person(s, "user", s["lead_id"], s["seller_link"].pk, kind="other")
    after = list(LeadContact.objects.order_by("id").values_list("id", "role", "side", "label", "is_primary", "position"))
    assert after == before


# --- rollback and query counts --------------------------------------------------------------


@pytest.mark.parametrize("op", ["add", "patch", "primary", "delete", "person"])
def test_failed_event_write_rolls_back(deal, monkeypatch, op):
    s = deal
    lid = s["lead_id"]
    extra = link_of(add_person(s, "user", lid, role="realtor", first_name="Ana"), role="realtor")["id"]
    snapshot = lambda: (  # noqa: E731
        list(LeadContact.objects.order_by("id").values_list("id", "role", "side", "label", "is_primary")),
        list(Contact.objects.order_by("id").values_list("id", "first_name", "version")),
        version(lid), LeadEvent.objects.count(),
    )
    before = snapshot()
    monkeypatch.setattr(contacts, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    client = api(s, "user")
    client.raise_request_exception = False
    if op == "add":
        res = client.post(contacts_url(s, lid), {"expected_version": version(lid), "role": "family",
                                                 "person": {"first_name": "Lost"}}, format="json")
    elif op == "patch":
        res = client.patch(contact_url(s, lid, extra), {"expected_version": version(lid), "label": "Lost"}, format="json")
    elif op == "primary":
        res = client.patch(contact_url(s, lid, extra), {"expected_version": version(lid), "is_primary": True}, format="json")
    elif op == "delete":
        res = client.delete(f"{contact_url(s, lid, extra)}?expected_version={version(lid)}")
    else:
        res = client.patch(person_url(s, lid, extra), {"expected_contact_version": 1, "first_name": "Lost"}, format="json")
    assert res.status_code == 500
    assert snapshot() == before


@pytest.mark.parametrize("n", [1, 12])
def test_contact_list_query_count_is_flat(deal, n, django_assert_max_num_queries):
    s = deal
    for i in range(n):
        add_person(s, "admin", s["lead_id"], role="buyer", first_name=f"B{i}")
    with django_assert_max_num_queries(7):
        res = api(s, "user").get(contacts_url(s, s["lead_id"]))
    assert res.status_code == 200 and len(res.json()["contacts"]) == n + 1


def test_write_query_counts_are_bounded(deal, django_assert_max_num_queries):
    """Measured on SQLite (including the helpers' one or two reads of the current versions): add 19,
    make primary 20, edit person 15; the bounds leave one query of slack."""
    s = deal
    lid = s["lead_id"]
    with django_assert_max_num_queries(20):
        add_person(s, "user", lid, role="realtor", first_name="Ana")
    link = LeadContact.objects.get(lead_id=lid, role="realtor").pk
    with django_assert_max_num_queries(21):
        patch_link(s, "user", lid, link, is_primary=True)
    with django_assert_max_num_queries(16):
        patch_person(s, "user", lid, link, first_name="Anna")
