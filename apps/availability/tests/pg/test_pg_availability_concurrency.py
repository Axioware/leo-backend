"""
Stage 11.4 Phase 2d on PostgreSQL: the availability and time-off write services under real overlap.

Every race makes two transactions really overlap. One ("holder") runs its call inside a
transaction that then stops at a Gate, uncommitted, holding every lock the call took. The other
("waiter") starts on its own verified connection, and the test waits until PostgreSQL itself
(``pg_blocking_pids``) reports it blocked by the holder, on the company row where the test says
so. Then the holder commits, and the test checks the waiter's result, the final rows, the audit
rows, that nothing was half-written, and that no connection or transaction was left behind.
Nothing relies on sleeping (the harness polls PostgreSQL; ``apps.access.tests.pg.concurrency``).

Deadlock retry is off (``_deadlock_retry_off``), so a lock-order fault surfaces as 40P01 instead
of being retried away. Each worker runs with a 15 s lock timeout, above ``deadlock_timeout``.
"""

import time
from datetime import date, timedelta

import pytest
from django.db import IntegrityError, transaction

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_member_access_level,
    clear_member_permission_override,
    set_member_permission_override,
    set_membership_status,
)
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence, sql
from apps.accounts.models import Company, CompanyMembership
from apps.availability import time_off as to
from apps.availability import write_services as ws
from apps.availability.models import AvailabilityChangeLog, MemberAvailability, MemberTimeOff, MemberWorkingHours
from apps.availability.services import get_settings
from apps.common import retry
from apps.invitations import services as invitation_services
from apps.invitations.tests.helpers import emailed
from apps.members import removal
from apps.members.tests.pg.support import hold

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
MANAGE = "team.manage_availability"
PASSWORD = "Sufficiently-long-9x"


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    """A retry would hide a lock-ordering fault."""
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    """Torn down before the database flush, so no worker can still hold a lock."""
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.fixture
def team(svc):
    """svc (admin, admin2, user, ro, manager with team.manage_access, other in c2) plus:
    avm, a User an Admin granted team.manage_availability; user2, a plain User."""
    s = svc
    s["avm"] = s["member"](s["c1"], "avm@example.com", "user")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    MembershipPermission.objects.create(membership=s["avm"], permission=s["catalog"][MANAGE], effect="grant")
    return s


# --- calls and checks -------------------------------------------------------------------------


def fresh(member):
    return CompanyMembership.objects.select_related("company").get(pk=member.pk)


def settings_version(s, name):
    target = fresh(s[name])
    return ws.settings_version(target.pk, get_settings(target))


def patch(s, who, target, version, **fields):
    actor = who if isinstance(who, Actor) else Actor.api(s[who])
    return lambda: ws.update_availability_settings(actor, s["c1"].pk, s[target].pk, expected_version=version, **fields)


def go(s, who, target, value=True):
    return lambda: ws.set_unavailable(Actor.api(s[who]), s["c1"].pk, s[target].pk, value)


def code(error):
    return getattr(error, "code", None)


def availability_logs():
    return list(AvailabilityChangeLog.objects.order_by("created_at", "kind"))


def waits_on_company(harness, waiter, holder):
    """PostgreSQL reports ``waiter`` blocked by ``holder``, waiting on the company row lock."""
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert "accounts_company" in query and "FOR NO KEY UPDATE" in query, query


def settled(harness):
    """Every worker finished; none of their connections (or open transactions) is left."""
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"
    # A closed connection leaves pg_stat_activity a moment later: poll, as Harness.close() does.
    deadline = time.monotonic() + WAIT
    while harness.live_backends():
        assert time.monotonic() <= deadline, f"worker connections left open: {harness.live_backends()}"
        time.sleep(0.01)  # pacing of the poll, not a correctness assumption
    pids = [w.pid for w in harness.workers if w.pid is not None]
    assert not sql(
        "SELECT pid FROM pg_stat_activity WHERE pid = ANY(%s) AND state LIKE 'idle in transaction%%'", [pids],
    )


def race(harness, holder_call, waiter_call):
    """holder first, stopped with its locks; waiter must block on the company row; holder commits."""
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    waits_on_company(harness, waiter, holder)
    gate.open()
    return holder, waiter


def nothing_written_for(member):
    assert not MemberAvailability.objects.filter(membership=member).exists()
    assert not MemberWorkingHours.objects.filter(membership=member).exists()
    assert not AvailabilityChangeLog.objects.filter(target=member).exists()


# --- 1-4: authority, target and company change while the write waits -------------------------------


def test_1_a_demotion_that_commits_while_the_patch_waits_is_seen(harness, team):
    """avm (manager) edits user's settings while an Admin demotes avm to Read Only."""
    version = settings_version(team, "user")
    holder, waiter = race(
        harness,
        lambda: change_member_access_level(Actor.api(team["admin"]), team["c1"].pk, team["avm"].pk, "read_only"),
        patch(team, "avm", "user", version, use_own_hours=True),
    )
    assert holder.result()[1].changed
    assert code(waiter.failure()) == "read_only_cannot_modify"
    settled(harness)
    assert fresh(team["avm"]).access_level == "read_only"
    assert AccessChangeLog.objects.filter(target=team["avm"], kind="access_level").count() == 1
    nothing_written_for(team["user"])
    evidence("1 demotion first: the waiting PATCH re-read the actor's level under the lock and was refused")


def test_1b_a_patch_that_commits_first_is_kept_and_the_demotion_follows(harness, team):
    version = settings_version(team, "user")
    holder, waiter = race(
        harness,
        patch(team, "avm", "user", version, use_own_hours=True),
        lambda: change_member_access_level(Actor.api(team["admin"]), team["c1"].pk, team["avm"].pk, "read_only"),
    )
    assert holder.result().changed and waiter.result()[1].changed
    settled(harness)
    assert MemberAvailability.objects.get(membership=team["user"]).use_own_hours is True
    assert [e.kind for e in availability_logs()] == ["hours_changed"]
    assert fresh(team["avm"]).access_level == "read_only"


def test_2_losing_manage_availability_while_the_patch_waits_is_seen(harness, team):
    version = settings_version(team, "user")
    holder, waiter = race(
        harness,
        lambda: clear_member_permission_override(Actor.api(team["admin"]), team["c1"].pk, team["avm"].pk, MANAGE),
        patch(team, "avm", "user", version, timezone="Asia/Karachi"),
    )
    assert holder.result()[1].changed
    assert code(waiter.failure()) == "not_authorized"
    settled(harness)
    assert not MembershipPermission.objects.filter(membership=team["avm"]).exists()
    assert AccessChangeLog.objects.filter(target=team["avm"], kind="cleared").count() == 1
    nothing_written_for(team["user"])
    evidence("2 grant cleared first: the waiting PATCH re-read the actor's overrides under the lock and was refused")


def test_3_removing_the_target_while_the_patch_waits_is_seen(harness, team):
    version = settings_version(team, "user")
    holder, waiter = race(
        harness,
        lambda: set_membership_status(Actor.api(team["admin"]), team["user"], "removed"),
        patch(team, "admin", "user", version, use_own_hours=True),
    )
    assert holder.result().changed
    assert code(waiter.failure()) == "member_not_found"
    settled(harness)
    assert fresh(team["user"]).status == "removed"
    nothing_written_for(team["user"])
    evidence("3 removal first: the waiting PATCH re-read the target under the lock: member_not_found")


def test_4_a_suspension_that_commits_while_the_patch_waits_is_seen(harness, team):
    """The Django admin suspends with a plain save(); its UPDATE holds the company row."""
    version = settings_version(team, "user")

    def suspend():
        company = Company.objects.get(pk=team["c1"].pk)
        company.status = Company.Status.SUSPENDED
        company.save()

    holder, waiter = race(harness, suspend, patch(team, "admin", "user", version, use_own_hours=True))
    holder.result()
    assert code(waiter.failure()) == "company_suspended"
    settled(harness)
    assert Company.objects.get(pk=team["c1"].pk).status == "suspended"
    nothing_written_for(team["user"])
    evidence("4 suspension first: the waiting PATCH read the committed status from the locked row")


# --- 5-8: two availability writes -------------------------------------------------------------------


def test_5_two_patches_with_the_same_version_one_wins(harness, team):
    version = settings_version(team, "user")
    holder, waiter = race(
        harness,
        patch(team, "user", "user", version, use_own_hours=True),
        patch(team, "admin", "user", version, timezone="Asia/Karachi"),
    )
    assert holder.result().changed
    assert code(waiter.failure()) == "stale_version"
    settled(harness)
    row = MemberAvailability.objects.get(membership=team["user"])
    assert (row.use_own_hours, row.timezone) == (True, "")
    assert [e.kind for e in availability_logs()] == ["hours_changed"]
    evidence("5 same version twice: exactly one PATCH committed, the other got 409 stale_version")


@pytest.mark.parametrize("first", ["edit", "cancel"])
def test_6_a_time_off_edit_racing_a_cancellation(harness, team, first):
    entry = MemberTimeOff.objects.create(
        membership=team["user"], starts_on=date.today() + timedelta(days=30),
        ends_on=date.today() + timedelta(days=31), effect="no_new_leads",
    )
    version = to.time_off_version(entry)
    edit = lambda: to.edit_time_off(Actor.api(team["user"]), team["c1"].pk, team["user"].pk, entry.pk,  # noqa: E731
                                    expected_version=version, note="moved")
    cancel = lambda: to.cancel_time_off(Actor.api(team["admin"]), team["c1"].pk, team["user"].pk, entry.pk,  # noqa: E731
                                        expected_version=version)
    holder, waiter = race(harness, *((edit, cancel) if first == "edit" else (cancel, edit)))
    holder.result()
    assert code(waiter.failure()) == "stale_version"
    settled(harness)
    entry.refresh_from_db()
    if first == "edit":
        assert entry.note == "moved" and entry.cancelled_at is None
        assert [e.kind for e in availability_logs()] == ["time_off_edited"]
    else:
        assert entry.note == "" and entry.cancelled_at is not None
        assert [e.kind for e in availability_logs()] == ["time_off_cancelled"]
    evidence(f"6 {first} first: the other write waited, then got 409 stale_version")


def test_7a_going_unavailable_twice_at_once_writes_once(harness, team):
    holder, waiter = race(harness, go(team, "user", "user"), go(team, "admin", "user"))
    assert holder.result().changed and not waiter.result().changed
    settled(harness)
    since = MemberAvailability.objects.get(membership=team["user"]).unavailable_since
    (row,) = availability_logs()
    assert row.kind == "went_unavailable" and row.new_value == {"unavailable_since": since.isoformat()}
    assert row.actor_id == team["user"].pk
    evidence("7a two 'go unavailable' at once: one change, one audit row, the second a no-op")


def test_7b_unavailable_then_back_in_order(harness, team):
    holder, waiter = race(harness, go(team, "user", "user"), go(team, "admin", "user", False))
    assert holder.result().changed and waiter.result().changed
    settled(harness)
    assert MemberAvailability.objects.get(membership=team["user"]).unavailable_since is None
    assert [e.kind for e in AvailabilityChangeLog.objects.order_by("created_at")] == ["went_unavailable", "back_available"]


def test_8_the_settings_row_is_created_once(harness, team):
    """No row yet: both writes would create it. The company lock serializes them."""
    version = settings_version(team, "user")
    holder, waiter = race(harness, go(team, "user", "user"), patch(team, "admin", "user", version, use_own_hours=True))
    assert holder.result().changed and waiter.result().changed  # going unavailable leaves the version alone
    settled(harness)
    (row,) = MemberAvailability.objects.filter(membership=team["user"])
    assert row.use_own_hours is True and row.unavailable_since is not None
    assert sorted(e.kind for e in availability_logs()) == ["hours_changed", "went_unavailable"]
    evidence("8 concurrent first writes: one settings row, both changes kept, no unique violation")


# --- 9-11: no deadlock with the other company-locking flows -------------------------------------------


@pytest.mark.parametrize("first", ["access", "availability"])
def test_9_no_deadlock_with_access_management(harness, team, first):
    version = settings_version(team, "user")
    access = lambda: set_member_permission_override(  # noqa: E731
        Actor.api(team["admin"]), team["c1"].pk, team["user2"].pk, OverrideSpec("ai.bot", "grant"))
    availability = patch(team, "avm", "user", version, use_own_hours=True)
    holder, waiter = race(harness, *((access, availability) if first == "access" else (availability, access)))
    holder.result(), waiter.result()
    settled(harness)
    assert MemberAvailability.objects.get(membership=team["user"]).use_own_hours is True
    assert MembershipPermission.objects.filter(membership=team["user2"], permission__code="ai.bot").exists()
    assert [e.kind for e in availability_logs()] == ["hours_changed"]
    assert AccessChangeLog.objects.filter(target=team["user2"], kind="grant").count() == 1
    evidence(f"9 {first} first: the other waited on the company row, then both committed; no 40P01")


@pytest.mark.parametrize("first", ["removal", "availability"])
def test_10_no_deadlock_with_member_removal(harness, team, first):
    target = fresh(team["user2"])
    expected = removal.removal_version(target, removal.holdings(target))
    remove = lambda: removal.remove_member(  # noqa: E731
        Actor.api(team["admin"]), team["c1"].pk, team["user2"].pk, expected_version=expected)
    availability = go(team, "avm", "user")
    holder, waiter = race(harness, *((remove, availability) if first == "removal" else (availability, remove)))
    holder.result(), waiter.result()
    settled(harness)
    assert fresh(team["user2"]).status == "removed"
    assert MemberAvailability.objects.get(membership=team["user"]).unavailable_since is not None
    assert [e.kind for e in availability_logs()] == ["went_unavailable"]
    evidence(f"10 {first} first: no deadlock with Stage 11.3 removal")


def test_10b_removing_the_member_whose_availability_is_being_changed(harness, team):
    """The availability change commits first; the removal then removes them and keeps the rows."""
    target = fresh(team["user"])
    expected = removal.removal_version(target, removal.holdings(target))
    holder, waiter = race(
        harness, go(team, "admin", "user"),
        lambda: removal.remove_member(Actor.api(team["admin"]), team["c1"].pk, team["user"].pk, expected_version=expected),
    )
    holder.result(), waiter.result()
    settled(harness)
    assert fresh(team["user"]).status == "removed"
    assert MemberAvailability.objects.filter(membership=team["user"]).count() == 1
    assert [e.kind for e in availability_logs()] == ["went_unavailable"]


@pytest.mark.parametrize("first", ["acceptance", "availability"])
def test_11_no_deadlock_with_invitation_acceptance(harness, team, first):
    result = invitation_services.create_invitation(Actor.api(team["admin"]), team["c1"].pk, "new-hire@example.com")
    token = emailed(result)
    version = settings_version(team, "user")
    accept = lambda: invitation_services.accept_invitation(token, password=PASSWORD)  # noqa: E731
    availability = patch(team, "avm", "user", version, timezone="Asia/Karachi")
    holder, waiter = race(harness, *((accept, availability) if first == "acceptance" else (availability, accept)))
    holder.result(), waiter.result()
    settled(harness)
    assert CompanyMembership.objects.filter(company=team["c1"], user__email="new-hire@example.com",
                                            status="active").count() == 1
    assert MemberAvailability.objects.get(membership=team["user"]).timezone == "Asia/Karachi"
    assert [e.kind for e in availability_logs()] == ["timezone_changed"]
    evidence(f"11 {first} first: no deadlock with invitation acceptance")


# --- 12: a failing audit insert rolls the business change back -----------------------------------------


def broken_log(original_kwargs_fn):
    """An audit insert PostgreSQL itself refuses (identity check: source api without an actor)."""

    def insert(*args, **kwargs):
        return AvailabilityChangeLog.objects.create(**original_kwargs_fn(*args, **kwargs))

    return insert


def _settings_row_kwargs(change, kind, old, new):
    return {"company_id": change.target.company_id, "target": change.target, "kind": kind,
            "old_value": old, "new_value": new, "source": "api", "actor": None}


def _time_off_row_kwargs(change, kind, entry, old, new):
    return {**_settings_row_kwargs(change, kind, old, new), "time_off": entry}


@pytest.mark.parametrize("operation", ["settings", "unavailable", "create", "edit", "cancel"])
def test_12_an_audit_insert_refused_by_postgresql_rolls_the_change_back(team, monkeypatch, operation):
    monkeypatch.setattr(ws, "_log", broken_log(_settings_row_kwargs))
    monkeypatch.setattr(to, "_log_entry", broken_log(_time_off_row_kwargs))
    entry = MemberTimeOff.objects.create(
        membership=team["user"], starts_on=date.today() + timedelta(days=30),
        ends_on=date.today() + timedelta(days=30), effect="no_new_leads",
    )
    before = list(MemberTimeOff.objects.values())
    version = to.time_off_version(entry)
    user = Actor.api(team["user"])
    call = {
        "settings": lambda: ws.update_availability_settings(
            user, team["c1"].pk, team["user"].pk, expected_version=settings_version(team, "user"),
            use_own_hours=True, timezone="Asia/Karachi",
            working_hours=[{"weekday": d, "enabled": True, "start_time": "09:00", "end_time": "17:00"} for d in range(7)]),
        "unavailable": lambda: ws.set_unavailable(user, team["c1"].pk, team["user"].pk, True),
        "create": lambda: to.create_time_off(user, team["c1"].pk, team["user"].pk,
                                             starts_on=date.today() + timedelta(days=40),
                                             ends_on=date.today() + timedelta(days=40), effect="no_appointments"),
        "edit": lambda: to.edit_time_off(user, team["c1"].pk, team["user"].pk, entry.pk,
                                         expected_version=version, note="x"),
        "cancel": lambda: to.cancel_time_off(user, team["c1"].pk, team["user"].pk, entry.pk, expected_version=version),
    }[operation]
    with pytest.raises(IntegrityError) as info:
        call()
    assert "availability_log_identity_valid" in str(info.value)
    assert not MemberAvailability.objects.exists() and not MemberWorkingHours.objects.exists()
    assert list(MemberTimeOff.objects.values()) == before and not AvailabilityChangeLog.objects.exists()
    assert not transaction.get_connection().in_atomic_block
    evidence(f"12 {operation}: PostgreSQL refused the audit row (23514); the whole change rolled back")


# --- lock order, observed --------------------------------------------------------------------------------


def test_the_settings_and_entry_rows_are_locked_after_the_company(harness, team):
    """A write stopped before its audit row holds the company row, the settings row and the entry."""
    entry = MemberTimeOff.objects.create(
        membership=team["user"], starts_on=date.today() + timedelta(days=30),
        ends_on=date.today() + timedelta(days=30), effect="no_new_leads",
    )
    MemberAvailability.objects.create(membership=team["user"])
    worker, gate = harness.start_paused(
        "writer",
        lambda: to.edit_time_off(Actor.api(team["user"]), team["c1"].pk, team["user"].pk, entry.pk,
                                 expected_version=to.time_off_version(entry), note="x"),
        to, "_log_entry", when="before",
    )
    locked = {
        row[0] for row in sql(
            "SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = %s AND l.locktype = 'relation'", [worker.pid])
    }
    tuples = sql("SELECT mode FROM pg_locks WHERE pid = %s AND locktype = 'transactionid'", [worker.pid])
    assert {"accounts_company", "availability_memberavailability", "availability_membertimeoff"} <= locked
    assert tuples  # it holds row locks (FOR UPDATE / FOR NO KEY UPDATE) inside its transaction
    gate.open()
    worker.result()
    settled(harness)
    assert MemberTimeOff.objects.get(pk=entry.pk).note == "x"


def test_a_write_on_another_company_does_not_wait(harness, team):
    """Companies do not block each other."""
    other = team["member"](team["c2"], "other-admin@example.com", "admin")
    holder, gate = hold(harness, "holder", go(team, "user", "user"))
    waiter = harness.start(
        "waiter", lambda: ws.set_unavailable(Actor.api(other), team["c2"].pk, team["other"].pk, True))
    assert harness.blocked_or_done(waiter, holder) == "done"
    waiter.result()
    gate.open()
    holder.result()
    settled(harness)
    assert MemberAvailability.objects.filter(unavailable_since__isnull=False).count() == 2


def test_access_services_still_lock_the_company_first(harness, team):
    """Sanity: the access service this file races against really takes the company row first."""
    holder, gate = hold(harness, "holder", go(team, "admin", "user"))
    waiter = harness.start(
        "waiter", lambda: access_services.change_access_level(Actor.api(team["admin"]), team["user2"], "read_only"))
    waits_on_company(harness, waiter, holder)
    gate.open()
    holder.result(), waiter.result()
    settled(harness)
    assert fresh(team["user2"]).access_level == "read_only"
