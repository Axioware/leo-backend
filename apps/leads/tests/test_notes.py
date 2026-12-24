"""
Stage L1b-3: lead notes: GET / POST leads/{id}/notes/, PATCH / DELETE leads/{id}/notes/{note_id}/.
Permissions (leads.edit; text and delete: author or Admin), scope, tenancy, archived / deleted leads,
validation, no-ops, events without note text, the lead version left alone, rollback, query counts.
"""

import pytest
from django.urls import reverse

from apps.accounts.models import Company
from apps.leads import editing, notes
from apps.leads.models import Lead, LeadEvent, LeadNote

from .conftest import api, lead_url, post_lead

pytestmark = pytest.mark.django_db


def notes_url(s, lead_id, company="c1"):
    return reverse("lead-notes", kwargs={"company_id": s[company].pk, "lead_id": lead_id})


def note_url(s, lead_id, note_id, company="c1"):
    return reverse("lead-note", kwargs={"company_id": s[company].pk, "lead_id": lead_id, "note_id": note_id})


def add(s, who, lead_id, body="Called the seller", company="c1", **extra):
    return api(s, who).post(notes_url(s, lead_id, company), {"body": body, **extra}, format="json")


def patch(s, who, lead_id, note_id, **body):
    return api(s, who).patch(note_url(s, lead_id, note_id), body, format="json")


def kinds(lead_id):
    return list(LeadEvent.objects.filter(lead_id=lead_id).order_by("created_at", "id").values_list("kind", flat=True))


@pytest.fixture
def lead(crm):
    s = crm
    # user holds the Sales seat (own scope sees it); user2 does not.
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()
    return s


def test_user_adds_a_note_with_author_and_timestamps(lead):
    s = lead
    lead_id = s["lead"]["id"]
    res = add(s, "user", lead_id, "  Seller wants 30 days  ")
    assert res.status_code == 201 and "no-store" in res["Cache-Control"]
    note = res.json()
    assert note["body"] == "Seller wants 30 days" and note["pinned"] is False
    assert note["author"]["membership_id"] == str(s["user"].pk)
    assert note["created_at"] and note["updated_at"]
    row = LeadNote.objects.get(pk=note["id"])
    assert row.company_id == s["c1"].pk and str(row.lead_id) == lead_id
    event = LeadEvent.objects.get(lead_id=lead_id, kind="note_added")
    assert event.data == {"note": note["id"], "pinned": False}
    assert event.actor_id == s["user"].pk


def test_adding_a_pinned_note_is_one_write(lead):
    s = lead
    note = add(s, "user", s["lead"]["id"], pinned=True).json()
    assert note["pinned"] is True
    assert kinds(s["lead"]["id"]).count("note_added") == 1 and "note_pinned" not in kinds(s["lead"]["id"])


def test_notes_do_not_change_the_lead_version(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id).json()
    patch(s, "user", lead_id, note["id"], body="changed", pinned=True)
    api(s, "user").delete(note_url(s, lead_id, note["id"]))
    assert Lead.objects.get(pk=lead_id).version == 1


def test_read_only_cannot_add_edit_pin_or_delete_but_can_list(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "admin", lead_id).json()
    assert add(s, "ro", lead_id).status_code == 403
    assert patch(s, "ro", lead_id, note["id"], pinned=True).status_code == 403
    assert api(s, "ro").delete(note_url(s, lead_id, note["id"])).status_code == 403
    listed = api(s, "ro").get(notes_url(s, lead_id))
    assert listed.status_code == 200 and listed.json()["count"] == 1
    assert LeadNote.objects.get(pk=note["id"]).pinned is False


def test_only_the_author_or_an_admin_changes_the_text_or_deletes(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "mine").json()
    # user (a User who can see and edit the lead) against a note written by someone else.
    admin_note = add(s, "admin", lead_id, "admin's").json()
    res = patch(s, "user", lead_id, admin_note["id"], body="hijack")
    assert res.status_code == 403 and res.json()["code"] == "not_note_author"
    res = api(s, "user").delete(note_url(s, lead_id, admin_note["id"]))
    assert res.status_code == 403 and res.json()["code"] == "not_note_author"
    # Sending the same text still needs authorship.
    assert patch(s, "user", lead_id, admin_note["id"], body="admin's").status_code == 403
    assert LeadNote.objects.get(pk=admin_note["id"]).body == "admin's"
    # The author can; an Admin can change anyone's.
    assert patch(s, "user", lead_id, note["id"], body="mine, edited").json()["body"] == "mine, edited"
    assert patch(s, "admin", lead_id, note["id"], body="by admin").json()["body"] == "by admin"
    assert api(s, "admin").delete(note_url(s, lead_id, note["id"])).status_code == 204


def test_anyone_who_can_edit_the_lead_pins_and_unpins(lead):
    s = lead
    lead_id = s["lead"]["id"]
    admin_note = add(s, "admin", lead_id).json()
    res = patch(s, "user", lead_id, admin_note["id"], pinned=True)
    assert res.status_code == 200 and res.json()["pinned"] is True
    assert patch(s, "user", lead_id, admin_note["id"], pinned=False).json()["pinned"] is False
    assert kinds(lead_id)[-2:] == ["note_pinned", "note_unpinned"]


def test_list_is_pinned_first_then_newest_and_hides_deleted(lead):
    s = lead
    lead_id = s["lead"]["id"]
    first = add(s, "user", lead_id, "first").json()
    second = add(s, "user", lead_id, "second").json()
    third = add(s, "user", lead_id, "third").json()
    patch(s, "user", lead_id, first["id"], pinned=True)
    api(s, "user").delete(note_url(s, lead_id, second["id"]))
    ids = [n["id"] for n in api(s, "user").get(notes_url(s, lead_id)).json()["results"]]
    assert ids == [first["id"], third["id"]]


def test_no_op_changes_write_nothing(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "same").json()
    before = (kinds(lead_id), LeadNote.objects.get(pk=note["id"]).updated_at)
    res = patch(s, "user", lead_id, note["id"], body="  same ", pinned=False)
    assert res.status_code == 200
    assert (kinds(lead_id), LeadNote.objects.get(pk=note["id"]).updated_at) == before


def test_each_change_writes_its_own_event(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "a").json()
    patch(s, "user", lead_id, note["id"], body="b", pinned=True)
    patch(s, "user", lead_id, note["id"], body="c")
    api(s, "user").delete(note_url(s, lead_id, note["id"]))
    assert kinds(lead_id)[-5:] == ["note_added", "note_edited", "note_pinned", "note_edited", "note_deleted"]


def test_event_payloads_never_contain_note_text(lead):
    s = lead
    lead_id = s["lead"]["id"]
    secret = "SECRET-SELLER-DETAIL"
    note = add(s, "user", lead_id, secret).json()
    patch(s, "user", lead_id, note["id"], body=secret + " 2", pinned=True)
    api(s, "user").delete(note_url(s, lead_id, note["id"]))
    events = LeadEvent.objects.filter(lead_id=lead_id, kind__startswith="note_")
    assert events.count() == 4
    for event in events:
        assert secret not in str(event.data)
        assert set(event.data) <= {"note", "pinned"}


@pytest.mark.parametrize("body", ["", "   ", "x" * 10_001, None, 5])
def test_body_validation(lead, body):
    s = lead
    res = api(s, "user").post(notes_url(s, s["lead"]["id"]), {"body": body}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    assert not LeadNote.objects.exists()


def test_body_of_exactly_ten_thousand_characters_is_accepted(lead):
    s = lead
    assert add(s, "user", s["lead"]["id"], "y" * 10_000).status_code == 201


def test_unknown_fields_and_empty_patch_are_rejected(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert add(s, "user", lead_id, author=str(s["admin"].pk)).json()["code"] == "unknown_field"
    note = add(s, "user", lead_id).json()
    assert patch(s, "user", lead_id, note["id"]).json()["code"] == "invalid_request"
    assert patch(s, "user", lead_id, note["id"], deleted_at="2020-01-01").json()["code"] == "unknown_field"
    assert patch(s, "user", lead_id, note["id"], body="").status_code == 400


def test_out_of_scope_lead_is_404_everywhere(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "admin", lead_id).json()
    for res in (
        api(s, "user2").get(notes_url(s, lead_id)),
        add(s, "user2", lead_id),
        patch(s, "user2", lead_id, note["id"], pinned=True),
        api(s, "user2").delete(note_url(s, lead_id, note["id"])),
    ):
        assert res.status_code == 404 and res.json()["code"] == "lead_not_found"


def test_assigning_a_seat_makes_the_notes_visible(lead):
    s = lead
    lead_id = s["lead"]["id"]
    add(s, "admin", lead_id)
    url = reverse("lead-seat", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "role": "tc"})
    api(s, "admin").put(url, {"expected_version": 1, "membership": str(s["user2"].pk)}, format="json")
    assert api(s, "user2").get(notes_url(s, lead_id)).json()["count"] == 1


def test_cross_company_and_unknown_ids(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "admin", lead_id).json()
    # A member of c2 using c1's lead under c2's URL, and under c1's URL.
    assert add(s, "other", lead_id, company="c2").json()["code"] == "lead_not_found"
    assert add(s, "other", lead_id).status_code == 404
    # Another lead's note through this lead's URL.
    other_lead = post_lead(s, "admin", first_name="Sam").json()
    res = patch(s, "admin", other_lead["id"], note["id"], pinned=True)
    assert res.status_code == 404 and res.json()["code"] == "note_not_found"
    unknown = "00000000-0000-0000-0000-000000000000"
    assert patch(s, "admin", lead_id, unknown, pinned=True).json()["code"] == "note_not_found"


def test_deleted_notes_cannot_be_changed_again(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id).json()
    assert api(s, "user").delete(note_url(s, lead_id, note["id"])).status_code == 204
    assert api(s, "user").delete(note_url(s, lead_id, note["id"])).json()["code"] == "note_not_found"
    assert patch(s, "user", lead_id, note["id"], pinned=True).status_code == 404
    assert LeadNote.objects.get(pk=note["id"]).deleted_at is not None


def test_archived_lead_accepts_notes_and_deleted_lead_is_404(lead):
    s = lead
    lead_id = s["lead"]["id"]
    archive = reverse("lead-archive", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    assert api(s, "admin").post(archive, {"expected_version": 1}, format="json").status_code == 200
    note = add(s, "user", lead_id).json()
    assert patch(s, "user", lead_id, note["id"], pinned=True).status_code == 200
    assert api(s, "admin").delete(f"{lead_url(s, lead_id)}?expected_version=2").status_code == 204
    assert api(s, "admin").get(notes_url(s, lead_id)).status_code == 404
    assert add(s, "admin", lead_id).json()["code"] == "lead_not_found"
    assert patch(s, "admin", lead_id, note["id"], body="x").json()["code"] == "lead_not_found"


def test_suspended_company_is_403(lead):
    s = lead
    lead_id = s["lead"]["id"]
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert api(s, "admin").get(notes_url(s, lead_id)).status_code == 403
    assert add(s, "admin", lead_id).status_code == 403


@pytest.mark.parametrize("op", ["add", "edit", "pin", "delete"])
def test_failed_event_write_rolls_back(lead, monkeypatch, op):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "keep").json()
    before = list(LeadNote.objects.values_list("id", "body", "pinned", "deleted_at", "updated_at"))
    events = LeadEvent.objects.count()
    monkeypatch.setattr(notes, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    client = api(s, "user")
    client.raise_request_exception = False
    if op == "add":
        res = client.post(notes_url(s, lead_id), {"body": "new"}, format="json")
    elif op == "edit":
        res = client.patch(note_url(s, lead_id, note["id"]), {"body": "lost"}, format="json")
    elif op == "pin":
        res = client.patch(note_url(s, lead_id, note["id"]), {"pinned": True}, format="json")
    else:
        res = client.delete(note_url(s, lead_id, note["id"]))
    assert res.status_code == 500
    assert list(LeadNote.objects.values_list("id", "body", "pinned", "deleted_at", "updated_at")) == before
    assert LeadEvent.objects.count() == events


def test_service_refuses_without_lead_edit_even_if_called_directly(lead):
    s = lead
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective

    from apps.access.exceptions import AccessDenied

    with pytest.raises(AccessDenied):
        notes.add_note(Actor.api(s["ro"]), s["c1"].pk, get_effective(s["ro"]), s["lead"]["id"], "x")
    assert editing.EDIT == "leads.edit"


@pytest.mark.parametrize("n", [1, 30])
def test_note_list_query_count_is_flat(lead, n, django_assert_max_num_queries):
    s = lead
    lead_id = s["lead"]["id"]
    for i in range(n):
        add(s, "admin" if i % 2 else "user", lead_id, f"note {i}")
    with django_assert_max_num_queries(10):
        res = api(s, "admin").get(notes_url(s, lead_id))
    assert res.status_code == 200 and len(res.json()["results"]) == min(n, 25)


def test_another_user_cannot_change_a_users_note(lead):
    s = lead
    lead_id = s["lead"]["id"]
    url = reverse("lead-seat", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "role": "tc"})
    api(s, "admin").put(url, {"expected_version": 1, "membership": str(s["user2"].pk)}, format="json")
    note = add(s, "user2", lead_id, "user2's").json()
    assert patch(s, "user", lead_id, note["id"], body="x").json()["code"] == "not_note_author"
    assert api(s, "user").delete(note_url(s, lead_id, note["id"])).json()["code"] == "not_note_author"
    assert patch(s, "user", lead_id, note["id"], pinned=True).status_code == 200
    assert patch(s, "user2", lead_id, note["id"], body="edited").status_code == 200


# --- L1b-3.1 ----------------------------------------------------------------------------------


def _note_events(lead_id):
    return LeadEvent.objects.filter(lead_id=lead_id, kind__startswith="note_").count()


def test_a_non_author_cannot_combine_body_and_pinned(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "admin", lead_id, "admin's").json()
    before = LeadNote.objects.values("body", "pinned", "updated_at").get(pk=note["id"])
    events = _note_events(lead_id)
    res = patch(s, "user", lead_id, note["id"], body="hijack", pinned=True)
    assert res.status_code == 403 and res.json()["code"] == "not_note_author"
    assert LeadNote.objects.values("body", "pinned", "updated_at").get(pk=note["id"]) == before
    assert _note_events(lead_id) == events
    # An Admin's equivalent combined change succeeds (here a second Admin on the first's note).
    s["admin2"] = s["member"](s["c1"], "admin2@example.com", "admin")
    res = patch(s, "admin2", lead_id, note["id"], body="edited", pinned=True)
    assert res.status_code == 200 and res.json()["body"] == "edited" and res.json()["pinned"] is True
    assert kinds(lead_id)[-2:] == ["note_edited", "note_pinned"]


def _stale_admin(s):
    """An Admin's permissions loaded, then the Admin demoted in the database (a committed demotion)."""
    from apps.access.actors import Actor
    from apps.access.resolver import get_effective
    from apps.accounts.models import CompanyMembership

    s["admin2"] = s["member"](s["c1"], "admin2@example.com", "admin")
    actor, effective = Actor.api(s["admin2"]), get_effective(s["admin2"])
    return actor, effective, CompanyMembership


@pytest.mark.parametrize("how", ["demoted", "removed", "account_disabled"])
def test_stale_admin_permissions_do_not_authorize_editing_another_members_note(lead, how):
    from apps.access.exceptions import AccessDenied

    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "user's").json()
    actor, effective, Membership = _stale_admin(s)
    if how == "demoted":
        Membership.objects.filter(pk=s["admin2"].pk).update(access_level="user")
    elif how == "removed":
        Membership.objects.filter(pk=s["admin2"].pk).update(status="removed")
    else:
        type(s["admin2"].user).objects.filter(pk=s["admin2"].user_id).update(is_active=False)
    events = _note_events(lead_id)
    with pytest.raises(AccessDenied) as caught:
        notes.update_note(actor, s["c1"].pk, effective, lead_id, note["id"], {"body": "stale"})
    assert caught.value.code == "not_note_author"
    assert LeadNote.objects.get(pk=note["id"]).body == "user's" and _note_events(lead_id) == events


def test_stale_admin_permissions_do_not_authorize_deleting_another_members_note(lead):
    from apps.access.exceptions import AccessDenied

    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "user's").json()
    actor, effective, Membership = _stale_admin(s)
    Membership.objects.filter(pk=s["admin2"].pk).update(access_level="user")
    with pytest.raises(AccessDenied) as caught:
        notes.delete_note(actor, s["c1"].pk, effective, lead_id, note["id"])
    assert caught.value.code == "not_note_author"
    assert LeadNote.objects.get(pk=note["id"]).deleted_at is None


def test_a_current_admin_still_edits_and_deletes_another_members_note(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "user's").json()
    actor, effective, _ = _stale_admin(s)
    assert notes.update_note(actor, s["c1"].pk, effective, lead_id, note["id"], {"body": "fixed"}).body == "fixed"
    notes.delete_note(actor, s["c1"].pk, effective, lead_id, note["id"])
    assert LeadNote.objects.get(pk=note["id"]).deleted_at is not None


def test_the_author_path_keeps_previously_loaded_permissions(lead):
    """Approved: the author path is not re-checked under lock (as L1b-1 edits); only the Admin path is."""
    s = lead
    lead_id = s["lead"]["id"]
    actor, effective, Membership = _stale_admin(s)
    note = notes.add_note(actor, s["c1"].pk, effective, lead_id, "my own")
    Membership.objects.filter(pk=s["admin2"].pk).update(access_level="user")
    assert notes.update_note(actor, s["c1"].pk, effective, lead_id, note.pk, {"body": "still mine"}).body == "still mine"
    notes.delete_note(actor, s["c1"].pk, effective, lead_id, note.pk)
    assert LeadNote.objects.get(pk=note.pk).deleted_at is not None


def test_pin_only_changes_are_not_rechecked(lead):
    s = lead
    lead_id = s["lead"]["id"]
    note = add(s, "user", lead_id, "user's").json()
    actor, effective, Membership = _stale_admin(s)
    Membership.objects.filter(pk=s["admin2"].pk).update(access_level="user")
    assert notes.update_note(actor, s["c1"].pk, effective, lead_id, note["id"], {"pinned": True}).pinned is True
