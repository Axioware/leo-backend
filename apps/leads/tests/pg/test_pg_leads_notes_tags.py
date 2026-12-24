"""
Stage L1b-3 on PostgreSQL: notes and tags under real overlap, and what the database refuses.

Lock order: every note write and every lead-tag change locks the LEAD row first (FOR NO KEY UPDATE,
no joins: ``editing._lock_visible``), then (notes) the note row. Tag catalogue writes lock only the
tag row (rename) or rely on the ``Lower(name)`` unique index (create). One transaction ("holder")
stops at a Gate, uncommitted, holding its locks; the other must be reported blocked by PostgreSQL
(``pg_blocking_pids``) on the expected statement before the holder commits. Nothing relies on
sleeping; deadlock retry is off.
"""

import time

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.common import retry
from apps.leads import editing, notes, services, tags
from apps.leads.models import Lead, LeadEvent, LeadNote, LeadTag, Tag
from apps.members.tests.pg.support import hold

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

FOREIGN_KEY, UNIQUE, CHECK = "23503", "23505", "23514"


def settled(harness):
    """Every worker finished; none of their connections (or open transactions) is left."""
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"
    deadline = time.monotonic() + WAIT
    while harness.live_backends():
        assert time.monotonic() <= deadline, f"worker connections left open: {harness.live_backends()}"
        time.sleep(0.01)  # pacing of the poll, not a correctness assumption
    pids = [w.pid for w in harness.workers if w.pid is not None]
    assert not sql(
        "SELECT pid FROM pg_stat_activity WHERE pid = ANY(%s) AND state LIKE 'idle in transaction%%'", [pids],
    )


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.fixture
def lead(crm):
    member = crm["admin"]
    crm["lead"] = services.create_lead(
        Actor.api(member), member.company_id, get_effective(member), services.NewLead(first_name="Pat"),
    ).lead
    crm["tag"] = Tag.objects.create(company=crm["c1"], name="Probate")
    crm["admin2"] = crm["member"](crm["c1"], "admin2@example.com", "admin")
    return crm


def call(s, who, func, *args):
    member = s[who]
    return lambda: func(Actor.api(member), member.company_id, get_effective(member), *args)


def blocked_on(harness, waiter, holder, text):
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert text in query, query


# --- tag catalogue --------------------------------------------------------------------------


def test_concurrent_creation_of_one_name_in_different_case_exactly_one_wins(harness, lead):
    s = lead
    holder, gate = hold(harness, "holder", call(s, "admin", tags.create_tag, "Vacant", ""))
    waiter = harness.start("waiter", call(s, "admin", tags.create_tag, "VACANT", ""))
    blocked_on(harness, waiter, holder, 'INSERT INTO "leads_tag"')
    gate.open()
    created = holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, tags.TagNameTaken)
    assert list(Tag.objects.filter(company=s["c1"], name__iexact="vacant").values_list("pk", "name")) == [
        (created.pk, "Vacant")
    ]
    evidence("case-insensitive duplicate: the waiter blocked on the unique index, then tag_name_taken")


def test_concurrent_rename_onto_one_name_exactly_one_wins(harness, lead):
    s = lead
    other = Tag.objects.create(company=s["c1"], name="Absentee")
    holder, gate = hold(harness, "holder", call(s, "admin", tags.update_tag, s["tag"].pk, {"name": "Hot"}))
    waiter = harness.start("waiter", call(s, "admin", tags.update_tag, other.pk, {"name": "hot"}))
    blocked_on(harness, waiter, holder, 'UPDATE "leads_tag"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, tags.TagNameTaken)
    assert Tag.objects.get(pk=other.pk).name == "Absentee"


# --- tags on a lead -------------------------------------------------------------------------


def test_two_adds_of_one_tag_at_once_link_it_once(harness, lead):
    s = lead
    args = (s["lead"].pk, s["tag"].pk)
    holder, gate = hold(harness, "holder", call(s, "admin", tags.add_tag, *args))
    waiter = harness.start("waiter", call(s, "admin2", tags.add_tag, *args))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    assert holder.result().changed
    assert waiter.result().changed is False
    settled(harness)
    assert LeadTag.objects.filter(lead=s["lead"]).count() == 1
    assert Lead.objects.get(pk=s["lead"].pk).version == 2
    assert LeadEvent.objects.filter(lead=s["lead"], kind="tag_added").count() == 1


def test_an_add_and_a_remove_at_once_apply_in_turn(harness, lead):
    s = lead
    args = (s["lead"].pk, s["tag"].pk)
    holder, gate = hold(harness, "holder", call(s, "admin", tags.add_tag, *args))
    waiter = harness.start("waiter", call(s, "admin", tags.remove_tag, *args))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    assert holder.result().changed and waiter.result().changed
    settled(harness)
    assert not LeadTag.objects.filter(lead=s["lead"]).exists()
    assert Lead.objects.get(pk=s["lead"].pk).version == 3
    kinds = list(LeadEvent.objects.filter(lead=s["lead"], kind__startswith="tag_").order_by("created_at", "id")
                 .values_list("kind", flat=True))
    assert kinds == ["tag_added", "tag_removed"]


def test_a_tag_change_and_a_lead_edit_at_the_same_version(harness, lead):
    s = lead
    holder, gate = hold(harness, "holder", call(s, "admin", tags.add_tag, s["lead"].pk, s["tag"].pk))
    waiter = harness.start("waiter", call(s, "admin", editing.update_lead, s["lead"].pk, 1, {"temperature": "hot"}))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == 2
    assert Lead.objects.get(pk=s["lead"].pk).temperature == ""


# --- notes ----------------------------------------------------------------------------------


def test_a_note_added_while_the_lead_is_being_deleted_is_refused(harness, lead):
    s = lead
    holder, gate = hold(harness, "deletion", call(s, "admin", editing.delete_lead, s["lead"].pk, 1))
    waiter = harness.start("note", call(s, "admin", notes.add_note, s["lead"].pk, "late note"))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, AccessValidationError) and error.code == "lead_not_found"
    assert not LeadNote.objects.filter(lead=s["lead"]).exists()
    assert not LeadEvent.objects.filter(lead=s["lead"], kind="note_added").exists()
    evidence("note vs deletion: the note waited on the lead row, then lead_not_found; no orphan note")


def test_a_deletion_waits_for_a_held_note(harness, lead):
    s = lead
    holder, gate = hold(harness, "note", call(s, "admin", notes.add_note, s["lead"].pk, "first"))
    waiter = harness.start("deletion", call(s, "admin", editing.delete_lead, s["lead"].pk, 1))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    note = holder.result()
    waiter.result()
    settled(harness)
    assert LeadNote.objects.get(pk=note.pk).lead.deleted_at is not None


def test_two_edits_of_one_note_apply_in_turn_and_the_last_wins(harness, lead):
    s = lead
    note = notes.add_note(Actor.api(s["admin"]), s["c1"].pk, get_effective(s["admin"]), s["lead"].pk, "v0")
    lead_id = s["lead"].pk
    holder, gate = hold(harness, "holder", call(s, "admin", notes.update_note, lead_id, note.pk, {"body": "A"}))
    waiter = harness.start("waiter", call(s, "admin", notes.update_note, lead_id, note.pk, {"body": "B"}))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    holder.result()
    waiter.result()
    settled(harness)
    assert LeadNote.objects.get(pk=note.pk).body == "B"
    assert LeadEvent.objects.filter(lead=s["lead"], kind="note_edited").count() == 2
    assert Lead.objects.get(pk=lead_id).version == 1  # notes never touch the lead version


def test_an_edit_waiting_on_a_deletion_of_the_note_is_note_not_found(harness, lead):
    s = lead
    note = notes.add_note(Actor.api(s["admin"]), s["c1"].pk, get_effective(s["admin"]), s["lead"].pk, "v0")
    lead_id = s["lead"].pk
    holder, gate = hold(harness, "deletion", call(s, "admin", notes.delete_note, lead_id, note.pk))
    waiter = harness.start("edit", call(s, "admin", notes.update_note, lead_id, note.pk, {"pinned": True}))
    blocked_on(harness, waiter, holder, '"leads_lead"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, AccessValidationError) and error.code == "note_not_found"
    row = LeadNote.objects.get(pk=note.pk)
    assert row.deleted_at is not None and row.pinned is False


# --- what the database refuses (company isolation) -------------------------------------------


def refused(sqlstate, constraint, func):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        func()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause


def _note(**fields):
    now = timezone.now()
    values = {"body": "x", "created_at": now, "updated_at": now, **fields}
    return lambda: LeadNote.objects.bulk_create([LeadNote(**values)])


def test_database_refuses_notes_that_mix_companies(lead):
    s = lead
    refused(FOREIGN_KEY, "leads_note_company_lead_fk", _note(company=s["c2"], lead=s["lead"], author=None))
    refused(FOREIGN_KEY, "leads_note_company_author_fk", _note(company=s["c1"], lead=s["lead"], author=s["other"]))
    refused(CHECK, "leads_note_body_not_empty", _note(company=s["c1"], lead=s["lead"], body=""))


def test_database_refuses_lead_tags_that_mix_companies_or_repeat(lead):
    s = lead
    foreign = Tag.objects.create(company=s["c2"], name="Probate")
    now = timezone.now()

    def link(company, tag):
        return lambda: LeadTag.objects.bulk_create([LeadTag(company=company, lead=s["lead"], tag=tag, created_at=now)])

    refused(FOREIGN_KEY, "leads_leadtag_company_tag_fk", link(s["c1"], foreign))
    refused(FOREIGN_KEY, None, link(s["c2"], foreign))  # the lead is c1's
    link(s["c1"], s["tag"])()
    refused(UNIQUE, "leads_leadtag_unique", link(s["c1"], s["tag"]))


def test_database_refuses_case_duplicates_and_untrimmed_tag_names(lead):
    s = lead
    now = timezone.now()

    def tag(name, company="c1"):
        return lambda: Tag.objects.bulk_create([Tag(company=s[company], name=name, created_at=now, updated_at=now)])

    refused(UNIQUE, "leads_tag_company_name_unique", tag("PROBATE"))
    refused(CHECK, "leads_tag_name_trimmed", tag(" Padded"))
    tag("PROBATE", "c2")()  # another company may


# --- the three-source timeline on PostgreSQL --------------------------------------------------


def test_the_timeline_union_with_notes_runs_on_postgresql(lead):
    """Events, stage history AND notes in one UNION ALL (typed placeholders, positional ORDER BY)."""
    from apps.leads import timeline

    s = lead
    actor, effective = Actor.api(s["admin"]), get_effective(s["admin"])
    kept = notes.add_note(actor, s["c1"].pk, effective, s["lead"].pk, "kept", True)
    gone = notes.add_note(actor, s["c1"].pk, effective, s["lead"].pk, "gone")
    notes.delete_note(actor, s["c1"].pk, effective, s["lead"].pk, gone.pk)
    tags.add_tag(actor, s["c1"].pk, effective, s["lead"].pk, s["tag"].pk)
    rows = list(timeline.activity(Lead.objects.get(pk=s["lead"].pk)))
    stamps = [r[2] for r in rows]
    assert stamps == sorted(stamps, reverse=True)
    items = timeline.render(rows)
    note_items = [i for i in items if i["type"] == "note"]
    assert [i["id"] for i in note_items] == [str(kept.pk)]
    assert note_items[0]["data"]["body"] == "kept" and note_items[0]["data"]["pinned"] is True
    assert note_items[0]["data"]["updated_at"] is not None and note_items[0]["created_at"] == kept.created_at
    assert items[0]["kind"] == "tag_added"
    others = [i for i in items if i["type"] != "note"]
    assert all(i["data"] is not None for i in others)
    assert {"stage_entered", "lead_created", "note_added", "note_deleted"} <= {i["kind"] for i in others}


# --- L1b-3.1: the Admin path of note text / deletion is re-checked under the company lock ------


def _admin2_note_setup(s):
    """A note written by the first Admin; ``admin2`` (an Admin too) will act on it."""
    return notes.add_note(Actor.api(s["admin"]), s["c1"].pk, get_effective(s["admin"]), s["lead"].pk, "admin's")


def demote(s, target, who="admin"):
    member = s[who]
    from apps.access import services as access_services

    return lambda: access_services.change_member_access_level(Actor.api(member), member.company_id, s[target].pk, "user")


def stale(s, who, func, *args):
    """``func`` with permissions loaded NOW (in the test thread), before the race: a stale Admin."""
    member = s[who]
    actor, effective = Actor.api(member), get_effective(member)
    return lambda: func(actor, member.company_id, effective, *args)


def test_a_committed_demotion_refuses_a_waiting_admin_note_edit(harness, lead):
    s = lead
    note = _admin2_note_setup(s)
    edit = stale(s, "admin2", notes.update_note, s["lead"].pk, note.pk, {"body": "stale edit"})
    holder, gate = hold(harness, "demotion", demote(s, "admin2"))
    waiter = harness.start("edit", edit)
    blocked_on(harness, waiter, holder, '"accounts_company"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert getattr(error, "code", None) == "not_note_author"
    assert LeadNote.objects.get(pk=note.pk).body == "admin's"
    assert not LeadEvent.objects.filter(lead=s["lead"], kind="note_edited").exists()
    evidence("demotion first: the Admin note edit waited on the company row, then not_note_author")


def test_a_demotion_waits_for_a_held_admin_note_edit(harness, lead):
    s = lead
    from apps.accounts.models import CompanyMembership

    note = _admin2_note_setup(s)
    holder, gate = hold(harness, "edit", stale(s, "admin2", notes.update_note, s["lead"].pk, note.pk, {"body": "by admin2"}))
    waiter = harness.start("demotion", demote(s, "admin2"))
    blocked_on(harness, waiter, holder, '"accounts_company"')
    gate.open()
    holder.result()
    waiter.result()
    settled(harness)
    assert LeadNote.objects.get(pk=note.pk).body == "by admin2"
    assert CompanyMembership.objects.get(pk=s["admin2"].pk).access_level == "user"
    evidence("edit first: the demotion waited on the company row until the edit committed")


def test_a_committed_removal_refuses_a_waiting_admin_note_deletion(harness, lead):
    s = lead
    from apps.accounts.models import CompanyMembership
    from apps.members.tests.pg.support import expected_version, remove

    note = _admin2_note_setup(s)
    plan = expected_version(s, "admin2")
    deletion = stale(s, "admin2", notes.delete_note, s["lead"].pk, note.pk)
    holder, gate = hold(harness, "removal", remove(s, "admin2", expected=plan))
    waiter = harness.start("deletion", deletion)
    blocked_on(harness, waiter, holder, '"accounts_company"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert getattr(error, "code", None) == "not_note_author"
    assert CompanyMembership.objects.get(pk=s["admin2"].pk).status == "removed"
    assert LeadNote.objects.get(pk=note.pk).deleted_at is None


def test_an_author_editing_their_own_note_takes_no_company_lock(harness, lead):
    """A transaction holding ONLY the company row (as access changes take first) does not stop it."""
    s = lead
    from apps.accounts.models import Company

    own = notes.add_note(Actor.api(s["admin2"]), s["c1"].pk, get_effective(s["admin2"]), s["lead"].pk, "mine")
    edit = stale(s, "admin2", notes.update_note, s["lead"].pk, own.pk, {"body": "still mine"})
    company_lock = lambda: Company.objects.select_for_update(no_key=True).get(pk=s["c1"].pk)  # noqa: E731
    holder, gate = hold(harness, "company lock", company_lock)
    waiter = harness.start("author edit", edit)
    assert harness.blocked_or_done(waiter, holder) == "done"
    assert waiter.result().body == "still mine"
    gate.open()
    holder.result()
    settled(harness)
    evidence("author path: finished while another transaction held the company row FOR NO KEY UPDATE")


def test_an_author_whose_own_demotion_is_in_flight_waits_only_on_their_membership_row(harness, lead):
    """
    The demotion locks the author's membership row FOR UPDATE; the edit's LeadEvent (actor = the
    author) needs FOR KEY SHARE on it for its foreign key, so it waits there — at the event insert,
    not on the company row — and then completes (author path: no re-check). Pre-existing for every
    write that records a member as actor; no cycle, since access changes never lock leads or notes.
    """
    s = lead
    own = notes.add_note(Actor.api(s["admin2"]), s["c1"].pk, get_effective(s["admin2"]), s["lead"].pk, "mine")
    edit = stale(s, "admin2", notes.update_note, s["lead"].pk, own.pk, {"body": "still mine"})
    holder, gate = hold(harness, "demotion", demote(s, "admin2"))
    waiter = harness.start("author edit", edit)
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert 'INSERT INTO "leads_leadevent"' in query and "accounts_company" not in query, query
    gate.open()
    holder.result()
    assert waiter.result().body == "still mine"
    settled(harness)
    evidence("author during own demotion: waited at the LeadEvent insert (membership FK), then completed")


# --- L1b-3.1: Unicode case-equivalent tag names --------------------------------------------------


def _folds(expression):
    return sql(f"SELECT {expression}")[0][0]


def _tags_url(s):
    from django.urls import reverse

    return reverse("tag-list", kwargs={"company_id": s["c1"].pk})


def _api(s, who):
    from apps.leads.tests.conftest import api

    return api(s, who)


UNICODE_CASES = [
    # (existing name, case-equivalent new name, capability check SQL)
    pytest.param("Straße", "STRAẞE", "lower('ẞ') = lower('ß')", id="sharp-s"),
    pytest.param("kelvin", "\u212aELVIN", "lower(chr(8490)) = 'k'", id="kelvin-sign"),
]


def _supported(check):
    if not _folds(check):
        pytest.skip(f"this database's LOWER() does not make the pair equal ({check} is false)")


@pytest.mark.parametrize("existing, clash, check", UNICODE_CASES)
def test_unicode_case_equivalent_create_is_409(lead, existing, clash, check):
    s = lead
    _supported(check)
    Tag.objects.create(company=s["c1"], name=existing)
    iexact_sees_it = Tag.objects.filter(company=s["c1"], name__iexact=clash).exists()
    res = _api(s, "admin").post(_tags_url(s), {"name": clash}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.filter(company=s["c1"], name__in=[existing, clash]).count() == 1
    evidence(f"{existing!r} vs {clash!r}: 409; the old iexact pre-check would have seen it: {iexact_sees_it}")


@pytest.mark.parametrize("existing, clash, check", UNICODE_CASES)
def test_unicode_case_equivalent_rename_is_409(lead, existing, clash, check):
    from django.urls import reverse

    s = lead
    _supported(check)
    Tag.objects.create(company=s["c1"], name=existing)
    url = reverse("tag-detail", kwargs={"company_id": s["c1"].pk, "tag_id": s["tag"].pk})
    res = _api(s, "admin").patch(url, {"name": clash}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.get(pk=s["tag"].pk).name == "Probate"


@pytest.mark.parametrize("existing, clash, check", UNICODE_CASES)
def test_unicode_duplicate_reaching_the_index_is_409_via_the_constraint_name(lead, monkeypatch, existing, clash, check):
    """With the pre-check bypassed, PostgreSQL's reported constraint name alone yields 409."""
    s = lead
    _supported(check)
    Tag.objects.create(company=s["c1"], name=existing)
    monkeypatch.setattr(tags, "_name_taken", lambda *a, **k: False)
    res = _api(s, "admin").post(_tags_url(s), {"name": clash}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.filter(company=s["c1"], name=clash).count() == 0
