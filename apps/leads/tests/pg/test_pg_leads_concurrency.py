"""
Stage L1a on PostgreSQL: lead creation under real overlap.

One transaction ("holder") runs ``create_lead`` and stops at a Gate, uncommitted, holding the
company's LeadCounter lock. The other ("waiter") starts on its own verified connection; the test
waits until PostgreSQL (``pg_blocking_pids``) reports it blocked by the holder, then lets the holder
commit. Nothing relies on sleeping. Deadlock retry is off, so a lock-order fault would surface.
"""

import pytest

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.pg.concurrency import Harness, evidence, sql
from apps.common import retry
from apps.contacts.models import ContactPoint
from apps.leads import services
from apps.leads.models import Lead, LeadContact, LeadCounter, LeadEvent
from apps.members.tests.pg.support import hold

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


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


def create(s, who, **fields):
    member = s[who]
    fields.setdefault("first_name", who)
    return lambda: services.create_lead(Actor.api(member), member.company_id, get_effective(member), services.NewLead(**fields))


def race(harness, holder_call, waiter_call):
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert "leads_leadcounter" in query, query
    gate.open()
    return holder, waiter


def settled(harness):
    for worker in harness.workers:
        assert worker.done.wait(15)
    pids = [w.pid for w in harness.workers if w.pid is not None]
    assert not sql("SELECT pid FROM pg_stat_activity WHERE pid = ANY(%s) AND state LIKE 'idle in transaction%%'", [pids])


@pytest.mark.parametrize("counter_exists", [False, True])
def test_concurrent_creations_get_distinct_consecutive_numbers(harness, crm, counter_exists):
    if counter_exists:
        LeadCounter.objects.create(company=crm["c1"], next_number=41)
    holder, waiter = race(harness, create(crm, "admin", phone="(312) 555-0101"), create(crm, "user", phone="(312) 555-0102"))
    first, second = holder.result().lead.number, waiter.result().lead.number
    settled(harness)
    start = 41 if counter_exists else 1
    assert (first, second) == (start, start + 1)
    assert LeadCounter.objects.get(company=crm["c1"]).next_number == start + 2
    assert Lead.objects.filter(company=crm["c1"]).count() == 2
    evidence(f"numbers {first},{second}: the waiter blocked on the counter row until the holder committed")


@pytest.mark.parametrize("second_phone", ["(312) 555-0142", "+1 312.555.0142"])
def test_concurrent_duplicate_phone_creates_one_lead(harness, crm, second_phone):
    holder, waiter = race(harness, create(crm, "admin", phone="312-555-0142"), create(crm, "admin", phone=second_phone))
    created = holder.result().lead
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, services.DuplicatePhone) and error.duplicates == [created.pk]
    assert Lead.objects.filter(company=crm["c1"]).count() == 1
    assert ContactPoint.objects.filter(normalized_value="+13125550142").count() == 1
    assert LeadEvent.objects.filter(kind="lead_created").count() == 1
    assert LeadCounter.objects.get(company=crm["c1"]).next_number == 2
    evidence("same phone twice at once: one lead, the second got duplicate_phone")


def test_add_property_waits_for_a_creation_and_sees_its_result(harness, crm):
    first = services.create_lead(Actor.api(crm["admin"]), crm["c1"].pk, get_effective(crm["admin"]),
                                 services.NewLead(first_name="A", phone="(312) 555-0142", street_address="1 Oak"))
    holder, waiter = race(
        harness,
        create(crm, "admin", phone="(512) 555-0100"),
        create(crm, "admin", phone="(312) 555-0142", street_address="9 Elm",
               on_duplicate=services.ADD_PROPERTY, duplicate_lead=first.lead.pk),
    )
    holder.result()
    added = waiter.result()
    settled(harness)
    assert added.lead.pk == first.lead.pk and added.added_property.street_address == "9 Elm"
    assert Lead.objects.filter(company=crm["c1"]).count() == 2


def test_other_companies_do_not_wait(harness, crm):
    holder, gate = hold(harness, "holder", create(crm, "admin", phone="(312) 555-0142"))
    other = harness.start("other", create(crm, "other", phone="(312) 555-0142"))
    assert harness.blocked_or_done(other, holder) == "done"
    assert other.result().lead.number == 1
    gate.open()
    holder.result()
    settled(harness)
    assert LeadContact.objects.count() == 2


def test_safety_net_rolls_back_a_committed_transaction_completely(crm, monkeypatch):
    """Real transaction (transactional test): a refused creation leaves no row, not even the counter."""
    from apps.contacts.models import Contact
    from apps.leads import scope
    from apps.leads.models import LeadProperty, LeadStageHistory, Property

    models = (Lead, Contact, ContactPoint, LeadContact, Property, LeadProperty, LeadStageHistory, LeadEvent, LeadCounter)
    before = [m.objects.count() for m in models]
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", False)
    with pytest.raises(services.AccessValidationError) as err:
        create(crm, "user", phone="(312) 555-0142", email="p@example.com", street_address="1 Oak")()
    assert err.value.code == "lead_would_be_inaccessible"
    assert [m.objects.count() for m in models] == before
    monkeypatch.setattr(scope, "CREATOR_IS_OWNER", True)
    created = create(crm, "user", phone="(312) 555-0142")().lead
    assert created.number == 1 and created.created_by_id == crm["user"].pk  # nothing was consumed
