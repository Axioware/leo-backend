"""
Stage L1b-1: GET leads/{id}/activity/: events AND stage history, newest first with a total order,
paginated, scoped, and in a flat number of queries.
"""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.access.actors import Actor
from apps.leads import timeline
from apps.leads.models import Lead, LeadEvent, LeadStageHistory
from apps.pipelines.models import Stage

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db


def activity_url(s, lead_id, company="c1"):
    return reverse("lead-activity", kwargs={"company_id": s[company].pk, "lead_id": lead_id})


def move(s, lead_id, stage_key, version):
    target = Stage.objects.get(company=s["c1"], board__key="active_leads", key=stage_key)
    url = reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    body = {"expected_version": version, "board": str(target.board_id), "stage": str(target.pk)}
    assert api(s, "admin").post(url, body, format="json").status_code == 200


def add_event(lead):
    event = LeadEvent(company_id=lead.company_id, lead=lead, kind="lead_updated", data={})
    event.set_actor(Actor.system())
    event.save()


@pytest.fixture
def lead(crm):
    s = crm
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()
    return s


def test_timeline_combines_events_and_stage_history_newest_first(lead):
    s = lead
    lead_id = s["lead"]["id"]
    move(s, lead_id, "discovery", 1)
    url = reverse("lead-archive", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    api(s, "admin").post(url, {"expected_version": 2}, format="json")
    res = api(s, "user").get(activity_url(s, lead_id))
    assert res.status_code == 200 and "no-store" in res["Cache-Control"]
    items = res.json()["results"]
    types = {(i["type"], i["kind"]) for i in items}
    assert ("stage_history", "stage_entered") in types and ("stage_history", "stage_changed") in types
    assert ("event", "lead_created") in types and ("event", "stage_changed") in types
    assert items[0]["kind"] == "lead_archived"
    stamps = [i["created_at"] for i in items]
    assert stamps == sorted(stamps, reverse=True)
    history = next(i for i in items if i["type"] == "stage_history" and i["kind"] == "stage_changed")
    assert history["data"]["to_stage"]["key"] == "discovery" and history["data"]["from_stage"]["key"] == "new_leads"
    assert history["data"]["board"]["key"] == "active_leads"
    assert history["actor"] == {"membership_id": str(s["admin"].pk), "name": history["actor"]["name"]}
    assert len(items) == res.json()["count"]


def test_equal_timestamps_have_a_total_stable_order(lead, monkeypatch):
    s = lead
    lead = Lead.objects.get(pk=s["lead"]["id"])
    at = timezone.now() + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    for _ in range(3):
        add_event(lead)
    history = LeadStageHistory(company_id=lead.company_id, lead=lead, board=lead.board, to_stage=lead.stage)
    history.set_actor(Actor.system())
    history.save()
    rows = list(timeline.activity(lead))
    assert [r[2] for r in rows[:4]] == [at] * 4
    assert (rows[0][0], rows[0][1]) == ("stage_history", history.pk)  # history sorts first at one instant
    event_ids = [r[1] for r in rows[1:4]]
    assert [r[0] for r in rows[1:4]] == ["event"] * 3 and event_ids == sorted(event_ids, reverse=True)
    assert list(timeline.activity(lead)) == rows


def test_pagination(lead):
    s = lead
    lead = Lead.objects.get(pk=s["lead"]["id"])
    for _ in range(30):
        add_event(lead)
    first = api(s, "admin").get(activity_url(s, lead.pk)).json()
    second = api(s, "admin").get(activity_url(s, lead.pk), {"page": 2}).json()
    # 30 events + creation (lead_created and seat_assigned events, one stage-history row) = 33
    assert first["count"] == 33 and len(first["results"]) == 25 and len(second["results"]) == 8
    seen = [i["id"] for i in first["results"] + second["results"]]
    assert len(set(seen)) == 33


def test_scope_and_tenancy(lead):
    s = lead
    open_lead = post_lead(s, "admin", first_name="Open").json()
    foreign = post_lead(s, "other", "c2", first_name="F", assign_to=str(s["other"].pk)).json()
    assert api(s, "user").get(activity_url(s, open_lead["id"])).status_code == 404
    assert api(s, "user2").get(activity_url(s, s["lead"]["id"])).status_code == 404
    assert api(s, "admin").get(activity_url(s, foreign["id"])).status_code == 404
    assert api(s, "other").get(activity_url(s, s["lead"]["id"])).status_code == 404
    assert api(s, "ro").get(activity_url(s, s["lead"]["id"])).status_code == 200


@pytest.mark.parametrize("moves", [1, 12])
def test_query_count_is_flat(lead, moves, django_assert_max_num_queries):
    s = lead
    lead_id = s["lead"]["id"]
    keys = ["discovery", "contact_made"]
    for i in range(moves):
        move(s, lead_id, keys[i % 2], i + 1)
    with django_assert_max_num_queries(12):
        assert api(s, "admin").get(activity_url(s, lead_id)).status_code == 200


# --- L1b-3: notes as the third source, note and tag events ---------------------------------


def notes_url(s, lead_id):
    return reverse("lead-notes", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})


def test_notes_appear_with_current_text_and_deleted_ones_disappear(lead):
    s = lead
    lead_id = s["lead"]["id"]
    kept = api(s, "user").post(notes_url(s, lead_id), {"body": "first draft"}, format="json").json()
    gone = api(s, "user").post(notes_url(s, lead_id), {"body": "to delete"}, format="json").json()
    note_url = reverse("lead-note", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "note_id": kept["id"]})
    api(s, "user").patch(note_url, {"body": "final text", "pinned": True}, format="json")
    gone_url = reverse("lead-note", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "note_id": gone["id"]})
    api(s, "user").delete(gone_url)
    items = api(s, "ro").get(activity_url(s, lead_id)).json()["results"]
    notes = [i for i in items if i["type"] == "note"]
    assert [n["id"] for n in notes] == [kept["id"]]
    note = notes[0]
    assert note["kind"] == "note" and note["source"] == "api"
    assert note["actor"]["membership_id"] == str(s["user"].pk)
    assert note["data"]["body"] == "final text" and note["data"]["pinned"] is True and note["data"]["updated_at"]
    assert note["created_at"] == kept["created_at"]
    kinds = [i["kind"] for i in items if i["type"] == "event"]
    for kind in ("note_added", "note_edited", "note_pinned", "note_deleted"):
        assert kind in kinds
    # The deleted note's events stay, and no event carries a note's text.
    for item in items:
        if item["type"] == "event":
            assert "to delete" not in str(item["data"]) and "final text" not in str(item["data"])


def test_tag_events_appear(lead):
    s = lead
    from apps.leads.models import Tag

    lead_id = s["lead"]["id"]
    tag = Tag.objects.create(company=s["c1"], name="Probate")
    url = reverse("lead-tag", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "tag_id": tag.pk})
    api(s, "user").put(url)
    api(s, "user").delete(url)
    items = api(s, "admin").get(activity_url(s, lead_id)).json()["results"]
    assert [i["kind"] for i in items[:2]] == ["tag_removed", "tag_added"]
    assert items[0]["data"] == {"tag": str(tag.pk)}


def test_a_note_sorts_between_history_and_events_at_one_instant(lead, monkeypatch):
    s = lead
    from apps.leads.models import LeadNote

    lead = Lead.objects.get(pk=s["lead"]["id"])
    at = timezone.now() + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: at)
    add_event(lead)
    note = LeadNote.objects.create(company_id=lead.company_id, lead=lead, author=s["user"], body="n")
    history = LeadStageHistory(company_id=lead.company_id, lead=lead, board=lead.board, to_stage=lead.stage)
    history.set_actor(Actor.system())
    history.save()
    rows = list(timeline.activity(lead))
    assert [r[0] for r in rows[:3]] == ["stage_history", "note", "event"]
    assert rows[1][1] == note.pk and [r[2] for r in rows[:3]] == [at] * 3
    assert list(timeline.activity(lead)) == rows


def test_pagination_counts_notes(lead):
    s = lead
    lead_id = s["lead"]["id"]
    for i in range(12):
        api(s, "user").post(notes_url(s, lead_id), {"body": f"n{i}"}, format="json")
    first = api(s, "admin").get(activity_url(s, lead_id)).json()
    second = api(s, "admin").get(activity_url(s, lead_id), {"page": 2}).json()
    # creation (3) + 12 notes + 12 note_added events = 27
    assert first["count"] == 27 and len(first["results"]) == 25 and len(second["results"]) == 2
    seen = [i["id"] for i in first["results"] + second["results"]]
    assert len(set(seen)) == 27


@pytest.mark.parametrize("n", [1, 15])
def test_query_count_is_flat_with_notes(lead, n, django_assert_max_num_queries):
    s = lead
    lead_id = s["lead"]["id"]
    for i in range(n):
        who = ("user", "admin", "ro")[i % 2]
        api(s, who).post(notes_url(s, lead_id), {"body": f"n{i}"}, format="json")
    with django_assert_max_num_queries(12):
        assert api(s, "admin").get(activity_url(s, lead_id)).status_code == 200
