"""
Stage L1b-4a.1 on PostgreSQL: people on a deal and the shared person under real overlap.

Lock orders under test (``leads.contacts``):
  - deal-level writes: lead row FOR NO KEY UPDATE (``editing._locked``), then link row(s);
  - person writes: link row FOR SHARE, then contact row FOR NO KEY UPDATE; the lead row is NOT
    locked (the event insert needs only its key).
One transaction ("holder") stops at a Gate, uncommitted, holding its locks; the other must be
reported blocked by PostgreSQL (``pg_blocking_pids``) on the expected statement before the holder
commits, or must finish while the holder still waits. Nothing relies on sleeping; deadlock retry
is off, so a deadlock would fail the test.
"""

import time

import pytest

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.common import retry
from apps.contacts.models import Contact
from apps.leads import contacts, editing, services
from apps.leads.models import Lead, LeadContact, LeadEvent
from apps.members.tests.pg.support import hold

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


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


def _new_lead(s, first_name):
    member = s["admin"]
    return services.create_lead(
        Actor.api(member), member.company_id, get_effective(member), services.NewLead(first_name=first_name),
    ).lead


@pytest.fixture
def deal(crm):
    s = crm
    s["lead"] = _new_lead(s, "Pat")
    s["seller"] = LeadContact.objects.get(lead=s["lead"])
    s["admin2"] = s["member"](s["c1"], "admin2@example.com", "admin")
    admin = s["admin"]
    added = contacts.add_contact(Actor.api(admin), admin.company_id, get_effective(admin), s["lead"].pk,
                                 s["lead"].version, role="realtor", person={"first_name": "Ana"})
    s["realtor"] = added.link
    s["buyer"] = contacts.add_contact(Actor.api(admin), admin.company_id, get_effective(admin), s["lead"].pk,
                                      added.lead.version, role="buyer", person={"first_name": "Bo"}).link
    return s


def call(s, who, func, *args, **kwargs):
    member = s[who]
    return lambda: func(Actor.api(member), member.company_id, get_effective(member), *args, **kwargs)


def blocked_on(harness, waiter, holder, text):
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert text in query, query


def lead_version(s):
    return Lead.objects.get(pk=s["lead"].pk).version


# --- deal level -----------------------------------------------------------------------------


def test_two_primary_swaps_at_once_one_wins_and_the_other_is_a_version_conflict(harness, deal):
    s = deal
    v = lead_version(s)
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.update_link, s["lead"].pk, s["realtor"].pk, v,
                                                {"is_primary": True}))
    waiter = harness.start("waiter", call(s, "admin2", contacts.update_link, s["lead"].pk, s["buyer"].pk, v,
                                          {"is_primary": True}))
    blocked_on(harness, waiter, holder, 'FROM "leads_lead"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, editing.VersionConflict) and error.current == v + 1
    primaries = list(LeadContact.objects.filter(lead=s["lead"], is_primary=True).values_list("pk", flat=True))
    assert primaries == [s["realtor"].pk]
    assert LeadContact.objects.get(pk=s["buyer"].pk).role == "buyer"
    evidence("concurrent primary swaps: the waiter blocked on the lead row, then version_conflict; one primary")


def test_removal_of_the_primary_waits_for_a_swap_that_frees_it(harness, deal):
    """Swap commits first; a removal sent with the pre-swap version is a conflict, never a primary-less deal."""
    s = deal
    v = lead_version(s)
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.update_link, s["lead"].pk, s["realtor"].pk, v,
                                                {"is_primary": True}))
    waiter = harness.start("waiter", call(s, "admin2", contacts.remove_link, s["lead"].pk, s["realtor"].pk, v))
    blocked_on(harness, waiter, holder, 'FROM "leads_lead"')
    gate.open()
    holder.result()
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert LeadContact.objects.filter(lead=s["lead"], is_primary=True).count() == 1


def test_two_adds_of_one_person_at_once_link_them_once(harness, deal):
    s = deal
    person = Contact.objects.create(company=s["c1"], first_name="Shared")
    v = lead_version(s)
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.add_contact, s["lead"].pk, v, role="family",
                                                contact_id=person.pk))
    waiter = harness.start("waiter", call(s, "admin2", contacts.add_contact, s["lead"].pk, v, role="other",
                                          contact_id=person.pk))
    blocked_on(harness, waiter, holder, 'FROM "leads_lead"')
    gate.open()
    holder.result()
    assert isinstance(waiter.failure(), editing.VersionConflict)
    settled(harness)
    assert LeadContact.objects.filter(lead=s["lead"], contact=person).count() == 1


# --- person level ---------------------------------------------------------------------------


def test_two_person_edits_with_one_version_cannot_overwrite_each_other(harness, deal):
    s = deal
    link = s["seller"]
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.update_person, s["lead"].pk, link.pk, 1,
                                                {"first_name": "First"}))
    waiter = harness.start("waiter", call(s, "admin2", contacts.update_person, s["lead"].pk, link.pk, 1,
                                          {"first_name": "Second"}))
    blocked_on(harness, waiter, holder, 'FROM "contacts_contact"')
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, contacts.ContactVersionConflict) and error.current == 2
    contact = Contact.objects.get(pk=link.contact_id)
    assert (contact.first_name, contact.version) == ("First", 2)
    evidence("concurrent person edits: the waiter blocked on the contact row, then contact_version_conflict")


def test_one_person_edited_through_two_deals_at_once_is_serialised_on_the_person(harness, deal):
    s = deal
    other = _new_lead(s, "Second deal")
    admin = s["admin"]
    shared = contacts.add_contact(Actor.api(admin), admin.company_id, get_effective(admin), other.pk, other.version,
                                  role="seller", contact_id=s["seller"].contact_id).link
    versions = {pk: Lead.objects.get(pk=pk).version for pk in (s["lead"].pk, other.pk)}
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.update_person, s["lead"].pk, s["seller"].pk, 1,
                                                {"last_name": "Via first"}))
    waiter = harness.start("waiter", call(s, "admin2", contacts.update_person, other.pk, shared.pk, 1,
                                          {"last_name": "Via second"}))
    blocked_on(harness, waiter, holder, 'FROM "contacts_contact"')
    gate.open()
    holder.result()
    assert isinstance(waiter.failure(), contacts.ContactVersionConflict)
    settled(harness)
    assert Contact.objects.get(pk=s["seller"].contact_id).last_name == "Via first"
    # No lead version moved for the person edit.
    assert {pk: Lead.objects.get(pk=pk).version for pk in versions} == versions


def test_a_person_edit_does_not_wait_for_an_edit_of_the_deal_card(harness, deal):
    """The lead row is held FOR NO KEY UPDATE by a lead edit; the person edit (event insert = key share) finishes."""
    s = deal
    v = lead_version(s)
    holder, gate = hold(harness, "holder", call(s, "admin", editing.update_lead, s["lead"].pk, v, {"temperature": "hot"}))
    person = harness.start("person", call(s, "admin2", contacts.update_person, s["lead"].pk, s["seller"].pk, 1,
                                          {"first_name": "Patricia"}))
    assert harness.blocked_or_done(person, holder) == "done"
    result = person.result()
    assert result.changed and result.contact.version == 2
    gate.open()
    holder.result()
    settled(harness)
    assert Lead.objects.get(pk=s["lead"].pk).version == v + 1  # only the lead edit moved it
    assert LeadEvent.objects.filter(lead=s["lead"], kind="contact_updated").count() == 1


def test_a_person_edit_through_a_link_being_removed_waits_and_then_finds_no_link(harness, deal):
    s = deal
    v = lead_version(s)
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.remove_link, s["lead"].pk, s["realtor"].pk, v))
    waiter = harness.start("waiter", call(s, "admin2", contacts.update_person, s["lead"].pk, s["realtor"].pk, 1,
                                          {"first_name": "Late"}))
    blocked_on(harness, waiter, holder, "FOR SHARE")
    gate.open()
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert getattr(error, "code", None) == "contact_link_not_found"
    assert Contact.objects.get(pk=s["realtor"].contact_id).first_name == "Ana"  # the person is kept, unedited


def test_a_removal_waits_for_a_person_edit_through_that_link_then_succeeds(harness, deal):
    s = deal
    holder, gate = hold(harness, "holder", call(s, "admin", contacts.update_person, s["lead"].pk, s["realtor"].pk, 1,
                                                {"first_name": "Anna"}))
    v = lead_version(s)
    waiter = harness.start("waiter", call(s, "admin2", contacts.remove_link, s["lead"].pk, s["realtor"].pk, v))
    blocked_on(harness, waiter, holder, 'FROM "leads_leadcontact"')
    gate.open()
    holder.result()
    waiter.result()
    settled(harness)
    assert not LeadContact.objects.filter(pk=s["realtor"].pk).exists()
    assert Contact.objects.get(pk=s["realtor"].contact_id).first_name == "Anna"


def test_one_primary_per_deal_is_enforced_by_postgresql(deal):
    from django.db import IntegrityError, transaction

    s = deal
    with pytest.raises(IntegrityError) as err, transaction.atomic():
        LeadContact.objects.filter(pk=s["realtor"].pk).update(is_primary=True)
    assert "leads_lc_one_primary" in str(err.value)


def test_side_and_role_rules_are_enforced_by_postgresql(deal):
    from django.db import IntegrityError, transaction

    s = deal
    for bad, name in (({"side": "buyer"}, "leads_lc_side_only_for_roles"),
                      ({"role": "co_owner"}, "leads_lc_role_valid"),
                      ({"label": " x"}, "leads_lc_label_trimmed")):
        with pytest.raises(IntegrityError) as err, transaction.atomic():
            LeadContact.objects.filter(pk=s["buyer"].pk).update(**bad)
        assert name in str(err.value)
