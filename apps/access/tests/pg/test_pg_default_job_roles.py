"""
Stage 11.0, F1 on PostgreSQL: the default job roles under real overlap.

``ensure_default_job_roles`` locks the company row first (FOR NO KEY UPDATE), so two callers
for one company run one after the other; a writer that takes no company lock (the Django
admin's job-role form) either commits first and is skipped by ON CONFLICT DO NOTHING, or
waits on the unique index and loses. Deadlock retry is off (conftest), so nothing can hide a
lock-order fault. Every race below is a real overlap: the second transaction is observed
blocked by, or finishing during, the first one's open transaction.
"""

from io import StringIO

import pytest
from django.core.management import call_command
from django.db import IntegrityError

from apps.accounts import provisioning
from apps.accounts import services as account_services
from apps.accounts.models import Company, JobRole, MembershipJobRole, User
from apps.accounts.services import assign_job_role, ensure_default_job_roles, unassign_job_role

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SLUGS = [slug for slug, _ in JobRole.DEFAULT_ROLES]


def nth_call_pause(gate, n):
    """A hook that pauses on the n-th call only (1-based)."""
    calls = {"n": 0}

    def hook():
        calls["n"] += 1
        if calls["n"] == n:
            gate.pause()

    return hook


def roles_of(company):
    return sorted(JobRole.objects.filter(company=company).values_list("slug", flat=True))


@pytest.fixture
def blank(db):
    return Company.objects.create(name="Blank", slug="blank")


def paused_seeding(harness, company, *, call=1, when="after"):
    """Worker "a" runs ensure_default_job_roles and pauses around its ``call``-th state read."""
    gate = harness.gate()
    hook = nth_call_pause(gate, call)
    harness.hook(account_services, "_default_role_state", "a", **{when: hook})
    a = harness.start("a", lambda: ensure_default_job_roles(company.pk))
    harness.wait_reached(gate, a)
    return a, gate


def test_two_seedings_of_one_company_run_one_after_the_other(harness, blank):
    a, gate = paused_seeding(harness, blank)  # holds the company lock, has read "all missing"
    b = harness.start("b", lambda: ensure_default_job_roles(blank.pk))
    harness.wait_blocked(b, by=a)
    assert '"accounts_company"' in harness.waiting_query(b)
    gate.open()
    assert a.result() == {slug: "created" for slug in SLUGS}
    assert b.result() == {slug: "present" for slug in SLUGS}
    assert roles_of(blank) == sorted(SLUGS)


def test_an_unlocked_writer_that_commits_first_is_skipped_without_an_error(harness, blank):
    a, gate = paused_seeding(harness, blank)  # read: "sales" missing
    # The admin's job-role form: a plain INSERT, no company lock. FOR NO KEY UPDATE does not
    # conflict with the KEY SHARE its foreign-key check takes, so it does not wait.
    b = harness.start("b", lambda: JobRole.objects.create(company_id=blank.pk, name="Sales", slug="sales").pk)
    assert harness.blocked_or_done(b, by=a) == "done"
    theirs = b.result()
    gate.open()
    result = a.result()
    assert result["sales"] == "present"  # theirs, so not reported as created
    assert [s for s, v in result.items() if v == "created"] == [s for s in SLUGS if s != "sales"]
    assert JobRole.objects.get(company=blank, slug="sales").pk == theirs
    assert roles_of(blank) == sorted(SLUGS)


def test_an_unlocked_writer_after_the_insert_waits_and_loses(harness, blank):
    # Pause BEFORE the re-read: the seven rows are inserted but not committed.
    a, gate = paused_seeding(harness, blank, call=2, when="before")
    b = harness.start("b", lambda: JobRole.objects.create(company_id=blank.pk, name="Sales", slug="sales"))
    harness.wait_blocked(b, by=a)  # on the unique index
    gate.open()
    assert a.result() == {slug: "created" for slug in SLUGS}
    assert isinstance(b.failure(), IntegrityError)
    assert roles_of(blank) == sorted(SLUGS)  # no duplicate


@pytest.mark.parametrize("first", ["seeding", "assignment"])
def test_seeding_and_job_role_assignment_serialise_on_the_company_without_deadlock(harness, roles, svc, first):
    """Both take the company row first, so either order completes (retry is off)."""
    company, member, role = svc["c1"], svc["user"], roles["a_sales"]
    if first == "seeding":
        a, gate = paused_seeding(harness, company)
        b = harness.start("b", lambda: assign_job_role(member, role))
    else:
        gate = harness.gate()
        harness.hook(account_services, "_lock", "a", after=gate.pause)
        a = harness.start("a", lambda: assign_job_role(member, role))
        harness.wait_reached(gate, a)
        b = harness.start("b", lambda: ensure_default_job_roles(company.pk))
    harness.wait_blocked(b, by=a)
    assert '"accounts_company"' in harness.waiting_query(b)
    gate.open()
    seeding = a.result() if first == "seeding" else b.result()
    assignment = b.result() if first == "seeding" else a.result()
    # The fixture's Sales and Operations roles are kept; the other five are added.
    assert seeding["sales"] == seeding["operations"] == "present" and seeding["underwriter"] == "created"
    assert assignment[1] is True
    assert MembershipJobRole.objects.filter(membership=member).count() == 1  # nobody else got a role
    assert len(roles_of(company)) == 7


def test_seeding_and_unassignment_do_not_deadlock(harness, roles, svc):
    member, role = svc["user"], roles["a_ops"]
    assign_job_role(member, role)
    a, gate = paused_seeding(harness, svc["c1"])
    b = harness.start("b", lambda: unassign_job_role(member, role))
    harness.wait_blocked(b, by=a)
    gate.open()
    assert a.result()["operations"] == "present" and b.result() is True


def test_a_backfill_during_a_provisioning_never_sees_the_uncommitted_company(harness, catalog):
    owner = User.objects.create_user(email="owner@example.com", password="Sufficiently-long-9")
    existing = Company.objects.create(name="Old", slug="old")
    gate = harness.gate()
    harness.hook(provisioning, "ensure_default_job_roles", "a", after=gate.pause)
    a = harness.start("a", lambda: provisioning.provision_workspace(owner, "Fresh").company.pk)
    harness.wait_reached(gate, a)  # new company and its roles written, not committed

    def backfill():
        out = StringIO()
        call_command("seed_default_job_roles", "--apply", stdout=out)
        return out.getvalue()

    b = harness.start("b", backfill)
    assert harness.blocked_or_done(b, by=a) == "done"  # nothing to wait for
    text = b.result()
    assert "old (trial)" in text and "fresh" not in text
    gate.open()
    fresh = a.result()
    assert len(roles_of(existing)) == 7 and len(roles_of(fresh)) == 7
    assert "= 14 present" in backfill()  # the rerun finds both complete


def test_the_lock_taken_is_for_no_key_update_on_the_company(blank):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        ensure_default_job_roles(blank.pk)
    first = next(q["sql"] for q in ctx.captured_queries if q["sql"] != "BEGIN")
    assert '"accounts_company"' in first and "FOR NO KEY UPDATE" in first
    inserts = [q["sql"] for q in ctx.captured_queries if q["sql"].startswith('INSERT INTO "accounts_jobrole"')]
    assert len(inserts) == 1 and "ON CONFLICT DO NOTHING" in inserts[0]
