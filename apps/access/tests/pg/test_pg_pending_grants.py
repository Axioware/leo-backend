"""
Pending members on separate connections. Every test makes the operations
genuinely overlap and says how:

  * ``race``: the first call is stopped while holding the company row lock (before
    its first audit write) and the test waits until PostgreSQL reports the second
    call blocked BY it (pg_blocking_pids), so the order is forced, not hoped for.
  * ``hold_before`` / ``hold_after``: an activation is stopped just before or after
    it reads its contributors, while the test commits the other change on its own
    connection.
Nothing waits on a timer to create an overlap.
"""

import threading
import time

import pytest
from django.db import IntegrityError, transaction

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    approve_pending_access as _approve,
    record_membership_created,
    pending_access_version,
    review_pending_access,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, User

from .concurrency import baseline, check_invariants, evidence, sql

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
BLOCKED, UNVERIFIABLE = "unauthorized_pending_grant", "unverifiable_pending_access"
DELETE, CREATE = "leads.delete", "leads.create"


@pytest.fixture
def team(svc):
    svc["pending"] = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    set_permission_override(SYSTEM, svc["manager"], OverrideSpec(DELETE, "grant"))
    return svc


def manager(team):
    return Actor.api(team["manager"])


def activate(team):
    return lambda: set_membership_status(Actor.api(team["admin"]), team["pending"].pk, "active")


# What the manager does to the pending member, and what taking their authority away means.
def prepare(team, kind):
    pending = team["pending"].pk
    if kind == "grant":
        return lambda: set_permission_override(manager(team), pending, OverrideSpec(DELETE, "grant")), DELETE
    if kind == "level":
        change_access_level(SYSTEM, pending, "read_only")
        return lambda: change_access_level(manager(team), pending, "user"), CREATE
    set_permission_override(SYSTEM, pending, OverrideSpec(CREATE, "deny"))
    return lambda: clear_permission_override(manager(team), pending, CREATE), CREATE


KINDS = ["grant", "level", "cleared_deny"]

LOSSES = {
    "deny": lambda t, code: set_permission_override(
        Actor.api(t["admin2"]), t["manager"].pk, OverrideSpec(code, "deny")
    ),
    "level": lambda t, code: change_access_level(Actor.api(t["admin2"]), t["manager"].pk, "read_only"),
    "status": lambda t, code: set_membership_status(Actor.api(t["admin2"]), t["manager"].pk, "removed"),
    "manage_access": lambda t, code: clear_permission_override(
        Actor.api(t["admin2"]), t["manager"].pk, "team.manage_access"
    ),
}


def race(harness, first, second, at="_log"):
    """
    Stop ``first`` holding the company lock (just before ``services.<at>``); ``second``
    must block on it, as PostgreSQL itself reports; then finish both.
    """
    holder, gate = harness.start_paused("first", first, services, at, when="before")
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.result(), waiter.outcome()


def hold(harness, call, function, when):
    """Run ``call`` until it reaches ``services.function``; return (worker, gate)."""
    return harness.start_paused("activation", call, services, function, when=when)


def code(error):
    return None if error is None else error.code


def status(team):
    return CompanyMembership.objects.get(pk=team["pending"].pk).status


def holds(team, permission):
    return resolver.has_perm(CompanyMembership.objects.get(pk=team["pending"].pk), permission)


def switch_off(member):
    User.objects.filter(pk=member.user_id).update(is_active=False)


# --- a change against activation, both orders ----------------------------------


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("first", ["change", "activation"])
def test_a_change_against_activation(harness, team, kind, first):
    change, permission = prepare(team, kind)
    start = baseline()
    calls = {"change": change, "activation": activate(team)}
    second = "activation" if first == "change" else "change"
    done, (result, error) = race(harness, calls[first], calls[second])
    assert error is None
    check_invariants(start, [done, result])
    assert status(team) == "active" and holds(team, permission)


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("kind", KINDS)
def test_the_makers_authority_changes_while_activation_waits(harness, team, kind, loss):
    change, permission = prepare(team, kind)
    change()
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSSES[loss](team, permission), activate(team))
    assert code(error) == BLOCKED  # decided from what the first change committed
    check_invariants(start, [done])
    assert status(team) == "pending"


@pytest.mark.parametrize("loss", LOSSES)
@pytest.mark.parametrize("kind", KINDS)
def test_an_activation_that_wins_is_not_undone_by_a_later_loss(harness, team, kind, loss):
    change, permission = prepare(team, kind)
    change()
    start = baseline()
    done, (result, error) = race(harness, activate(team), lambda: LOSSES[loss](team, permission))
    assert error is None
    check_invariants(start, [done, result])
    assert status(team) == "active" and holds(team, permission)


@pytest.mark.parametrize(
    "loss, expected",
    [("deny", "exceeds_grant_ceiling"), ("level", "not_authorized"), ("status", "actor_inactive"),
     ("manage_access", "not_authorized")],
)
def test_a_waiting_change_uses_the_actors_new_authority(harness, team, loss, expected):
    change, permission = prepare(team, "grant")
    start = baseline()
    done, (_, error) = race(harness, lambda: LOSSES[loss](team, permission), change)
    assert code(error) == expected
    check_invariants(start, [done])
    assert not MembershipPermission.objects.filter(membership=team["pending"]).exists()


def test_admin_and_manager_change_the_same_pending_member(harness, team):
    start = baseline()
    admin_deny = lambda: set_permission_override(
        Actor.api(team["admin"]), team["pending"].pk, OverrideSpec(DELETE, "deny")
    )
    manager_grant = lambda: set_permission_override(
        manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")
    )
    done, (result, error) = race(harness, admin_deny, manager_grant)
    assert error is None  # the manager holds it, so may replace the deny
    check_invariants(start, [done, result])
    assert activate(team)().changed and holds(team, DELETE)


# --- approval -------------------------------------------------------------------


def test_an_approval_and_a_manager_change_are_serialised(harness, team):
    start = baseline()
    approve = lambda: _approve(
        Actor.api(team["admin"]), team["pending"].pk, pending_access_version(team["pending"])
    )
    grant = lambda: set_permission_override(
        manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")
    )
    done, (result, error) = race(harness, approve, grant)
    assert error is None
    check_invariants(start, [done, result])
    kinds = list(
        AccessChangeLog.objects.filter(target=team["pending"]).order_by("sequence").values_list("kind", flat=True)
    )
    assert kinds == ["approved", "grant"]  # the approval saw the state before the grant
    assert activate(team)().changed


# --- the account of a maker is switched off --------------------------------------


def granted_by_manager(team):
    set_permission_override(manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant"))


def test_an_account_switched_off_before_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "before")
    harness.start("off", lambda: switch_off(team["manager"])).result()  # commits meanwhile
    assert not activation.done.is_set()
    gate.open()
    assert code(activation.outcome()[1]) == BLOCKED
    assert status(team) == "pending"


def test_an_account_switched_off_after_the_contributors_are_read(harness, team):
    """Equivalent to activating first: the account is switched off afterwards."""
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "after")
    harness.start("off", lambda: switch_off(team["manager"])).result()
    assert not activation.done.is_set()
    gate.open()
    assert activation.outcome()[1] is None
    assert status(team) == "active" and holds(team, DELETE)


def test_an_uncommitted_switch_off_does_not_block_or_count(harness, team):
    granted_by_manager(team)
    gate = harness.gate()

    def switch_off_and_wait():
        with transaction.atomic():
            switch_off(team["manager"])
            gate.pause()  # still uncommitted

    off = harness.start("off", switch_off_and_wait)
    harness.wait_reached(gate, off)
    assert activate(team)() is not None  # the same snapshot rule as any reader: not blocked
    assert status(team) == "active"
    gate.open()
    off.result()


# --- the permission catalog --------------------------------------------------------


def retire(code_):
    return lambda: catalog_sync.sync([d for d in registry.all_definitions() if d.code != code_])


def test_a_sync_committing_before_the_contributors_are_read(harness, team):
    """The maker held leads.delete through a grant that the sync retires."""
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "before")
    harness.start("sync", retire(DELETE)).result()
    assert not activation.done.is_set()
    gate.open()
    assert code(activation.outcome()[1]) == BLOCKED


def test_a_sync_committing_after_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    activation, gate = hold(harness, activate(team), "_contributor_facts", "after")
    harness.start("sync", retire(DELETE)).result()
    assert not activation.done.is_set()
    gate.open()
    assert activation.outcome()[1] is None  # one snapshot: it saw the catalog before the sync
    assert status(team) == "active"


def test_a_sync_still_running_does_not_block_or_change_the_verdict(harness, team):
    granted_by_manager(team)
    sync, gate = harness.start_paused("sync", retire(DELETE), catalog_sync, "apply_plan")
    assert activate(team)().changed  # sees the catalog before the uncommitted sync
    assert not sync.done.is_set()
    gate.open()
    sync.result()
    assert status(team) == "active"


def test_the_write_time_verdict_does_not_depend_on_the_catalog(harness, team):
    """Retired overrides count as in force, so a sync cannot flip a grant-limit decision."""
    set_permission_override(SYSTEM, team["pending"].pk, OverrideSpec(CREATE, "deny"))
    set_permission_override(SYSTEM, team["manager"].pk, OverrideSpec(CREATE, "deny"))
    clear = lambda: clear_permission_override(manager(team), team["pending"].pk, CREATE)
    worker, gate = harness.start_paused("writer", clear, services, "_lock_permissions", when="before")
    harness.start("sync", retire(CREATE)).result()
    assert not worker.done.is_set()
    gate.open()
    assert code(worker.outcome()[1]) == "exceeds_grant_ceiling"


# =====================================================================
# Review follow-up: approval precondition, sequence allocation, starting level
# =====================================================================

STALE = "stale_approval"


def version(team):
    return pending_access_version(team["pending"])


def approver(team, who="admin", reviewed=None):
    reviewed = version(team) if reviewed is None else reviewed
    return lambda: _approve(Actor.api(team[who]), team["pending"].pk, reviewed)


def needs_approval(team):
    """A manager's grant whose maker has since left: activation is blocked until approved."""
    granted_by_manager(team)
    LOSSES["status"](team, DELETE)


def kinds_of(team):
    return list(
        AccessChangeLog.objects.filter(target=team["pending"])
        .order_by("sequence")
        .values_list("kind", flat=True)
    )


def wait_all_blocked(harness, workers):
    """Every worker is waiting on a lock, as PostgreSQL reports it (or is already done)."""
    for worker in workers:
        deadline = time.monotonic() + 30
        while not harness.blockers(worker):
            assert not worker.done.is_set(), f"{worker.name} finished instead of waiting"
            assert time.monotonic() < deadline, f"{worker.name} never waited"
            time.sleep(0.01)  # poll pacing only


# --- the version is checked under the lock ---------------------------------------


def test_a_manager_change_committing_between_review_and_approval_makes_it_stale(harness, team):
    reviewed = version(team)
    start = baseline()
    done, (_, error) = race(
        harness,
        lambda: set_permission_override(manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")),
        approver(team, reviewed=reviewed),
    )
    assert code(error) == STALE
    check_invariants(start, [done])
    assert kinds_of(team) == ["grant"]  # not even one approval row
    # A fresh review sees the grant and can approve it.
    assert approver(team)().changed and activate(team)().changed


def test_an_approval_committing_before_a_manager_change_covers_only_what_was_reviewed(harness, team):
    reviewed = version(team)
    start = baseline()
    done, (result, error) = race(
        harness,
        approver(team, reviewed=reviewed),
        lambda: set_permission_override(manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")),
    )
    assert error is None
    check_invariants(start, [done, result])
    assert kinds_of(team) == ["approved", "grant"]  # the grant came after: judged on its own
    LOSSES["status"](team, DELETE)
    assert code(_activation_error(team)) == BLOCKED  # the approval did not cover it


def _activation_error(team):
    try:
        activate(team)()
    except AccessValidationError as exc:
        return exc
    return None


def test_a_level_change_committing_between_review_and_approval_makes_it_stale(harness, team):
    reviewed = version(team)
    start = baseline()
    done, (_, error) = race(
        harness,
        lambda: change_access_level(Actor.api(team["admin2"]), team["pending"].pk, "read_only"),
        approver(team, reviewed=reviewed),
    )
    assert code(error) == STALE
    check_invariants(start, [done])
    assert kinds_of(team) == ["access_level"]


def test_an_approval_committing_before_a_level_change(harness, team):
    start = baseline()
    done, (result, error) = race(
        harness,
        approver(team),
        lambda: change_access_level(Actor.api(team["admin2"]), team["pending"].pk, "read_only"),
    )
    assert error is None
    check_invariants(start, [done, result])
    assert kinds_of(team) == ["approved", "access_level"]


def test_two_approvals_of_the_same_review_only_one_wins(harness, team):
    needs_approval(team)
    reviewed = version(team)
    start = baseline()
    done, (_, error) = race(
        harness, approver(team, "admin", reviewed), approver(team, "admin2", reviewed)
    )
    assert code(error) == STALE
    check_invariants(start, [done])
    assert AccessChangeLog.objects.filter(target=team["pending"], kind="approved").count() == 2


# --- approval against activation, both orders --------------------------------------


def test_an_approval_committing_before_an_activation_lets_it_through(harness, team):
    needs_approval(team)
    start = baseline()
    done, (result, error) = race(harness, approver(team), activate(team))
    assert error is None  # the activation waited, then saw the approval
    check_invariants(start, [done, result])
    assert status(team) == "active" and holds(team, DELETE)


def test_an_activation_committing_before_an_approval_is_refused_and_changes_nothing(harness, team):
    needs_approval(team)
    reviewed = version(team)
    start = baseline()
    holder, gate = harness.start_paused(
        "first", activate(team), services, "_assert_pending_access_authorized", when="before"
    )
    waiter = harness.start("second", approver(team, reviewed=reviewed))
    harness.wait_blocked(waiter, holder)
    gate.open()
    assert code(holder.outcome()[1]) == BLOCKED
    assert waiter.result().changed  # a refusal wrote nothing, so the version is still current
    check_invariants(start, [waiter.result()])
    assert status(team) == "pending"
    assert activate(team)().changed


# --- approval against the approver losing the Admin level -------------------------


def demote(team, who="admin2", by="admin"):
    return lambda: change_access_level(Actor.api(team[by]), team[who].pk, "user")


def test_a_demotion_committing_before_an_approval_refuses_it(harness, team):
    needs_approval(team)
    start = baseline()
    done, (_, error) = race(harness, demote(team), approver(team, "admin2"))
    assert code(error) == "not_authorized"  # the approver is re-read after the company lock
    check_invariants(start, [done])
    assert not AccessChangeLog.objects.filter(kind="approved").exists()


def test_an_approval_committing_before_a_demotion_stops_counting_afterwards(harness, team):
    needs_approval(team)
    start = baseline()
    done, (result, error) = race(harness, approver(team, "admin2"), demote(team))
    assert error is None
    check_invariants(start, [done, result])
    assert code(_activation_error(team)) == BLOCKED  # the approver is no longer an Admin
    assert approver(team, "admin")().changed and activate(team)().changed


# --- the starting level is recorded exactly once, first --------------------------------


@pytest.fixture
def invitee(team):
    team["pending"] = team["member"](team["c1"], "invitee@example.com", "read_only", status="pending")
    return team["pending"]


def record(team):
    return lambda: record_membership_created(Actor.api(team["admin"]), team["pending"].pk)


def test_a_record_committing_before_a_manager_change_comes_first(harness, team, invitee):
    start = baseline()
    done, (result, error) = race(
        harness, record(team),
        lambda: set_permission_override(manager(team), invitee.pk, OverrideSpec(DELETE, "deny")),
    )
    assert error is None
    check_invariants(start, [done, result])
    assert list(
        AccessChangeLog.objects.filter(target=invitee).order_by("sequence")
        .values_list("kind", "sequence")
    ) == [("created", 1), ("deny", 2)]
    assert activate(team)().changed


def test_a_manager_change_committing_before_a_record_refuses_the_record(harness, team, invitee):
    start = baseline()
    done, (_, error) = race(
        harness,
        lambda: set_permission_override(manager(team), invitee.pk, OverrideSpec(DELETE, "deny")),
        record(team),
    )
    assert code(error) == "not_new"
    check_invariants(start, [done])
    assert kinds_of(team) == ["deny"]


def test_two_records_for_the_same_membership_only_one_is_written(harness, team, invitee):
    start = baseline()
    done, (_, error) = race(harness, record(team), record(team))
    assert code(error) == "not_new"
    check_invariants(start, [done])
    assert kinds_of(team) == ["created"]


# --- sequence allocation ---------------------------------------------------------------


def test_concurrent_writers_number_their_entries_uniquely_and_without_gaps(harness, team):
    pk = team["pending"].pk
    calls = [
        lambda: set_permission_override(Actor.api(team["admin"]), pk, OverrideSpec("leads.edit", "deny")),
        lambda: set_permission_override(Actor.api(team["admin2"]), pk, OverrideSpec("leads.view", "deny")),
        lambda: set_permission_override(manager(team), pk, OverrideSpec(DELETE, "grant")),
        lambda: set_permission_override(SYSTEM, pk, OverrideSpec("support.use", "deny")),
        lambda: set_permission_override(Actor.api(team["admin"]), pk, OverrideSpec("leads.create", "deny")),
        lambda: set_permission_override(Actor.api(team["admin2"]), pk, OverrideSpec("ai.bot", "deny")),
    ]
    start = baseline()
    holder, gate = harness.start_paused("first", calls[0], services, "_log", when="before")
    waiters = [harness.start(f"w{i}", call) for i, call in enumerate(calls[1:])]
    wait_all_blocked(harness, waiters)  # all six are in the lock queue at once
    assert not any(w.done.is_set() for w in waiters)
    gate.open()
    results = [holder.result()] + [w.result() for w in waiters]
    sequences = list(
        AccessChangeLog.objects.filter(target_id=pk).values_list("sequence", flat=True)
    )
    assert sorted(sequences) == list(range(1, len(calls) + 1))  # unique, no gaps, no NULL
    check_invariants(start, results)
    # And it is the order they were written in: created_at never goes backwards.
    stamps = list(
        AccessChangeLog.objects.filter(target_id=pk).order_by("sequence").values_list("created_at", flat=True)
    )
    assert stamps == sorted(stamps)


def test_a_rolled_back_write_leaves_no_gap(team):
    """The number comes from the same INSERT, so a rollback takes it with it."""
    pk = team["pending"].pk
    set_permission_override(SYSTEM, pk, OverrideSpec("leads.edit", "deny"))
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            set_permission_override(SYSTEM, pk, OverrideSpec("leads.view", "deny"))
            raise RuntimeError("the caller's transaction fails after the entry was written")
    set_permission_override(SYSTEM, pk, OverrideSpec("leads.create", "deny"))
    assert sorted(
        AccessChangeLog.objects.filter(target_id=pk).values_list("sequence", flat=True)
    ) == [1, 2]


def log_row(team, **fields):
    row = dict(
        company_id=team["c1"].pk, target=team["pending"], source="system", kind="deny",
        permission=Permission.objects.get(code="leads.edit"), old_value="", new_value="deny",
    )
    row.update(fields)
    with transaction.atomic():
        return AccessChangeLog.objects.create(**row)


def test_the_database_refuses_a_duplicate_sequence_but_allows_legacy_nulls(team):
    log_row(team, sequence=1)
    with pytest.raises(IntegrityError):
        log_row(team, sequence=1)
    log_row(team, sequence=None)
    log_row(team, sequence=None)  # several unordered legacy rows are fine
    log_row(team, sequence=1, target=team["user"])  # per target


@pytest.mark.parametrize("kind, permission", [("approved", False), ("approved", True), ("created", False)])
def test_the_database_accepts_the_new_kinds(team, kind, permission):
    row = log_row(team, kind=kind, sequence=7,
                  permission=Permission.objects.get(code="leads.edit") if permission else None)
    assert row.pk


@pytest.mark.parametrize(
    "kind, with_permission", [("created", True), ("grant", False), ("whatever", False)]
)
def test_the_database_refuses_inconsistent_kinds(team, kind, with_permission):
    permission = Permission.objects.get(code="leads.edit") if with_permission else None
    with pytest.raises(IntegrityError):
        log_row(team, sequence=3, kind=kind, permission=permission)


def test_the_audit_log_stays_append_only(team):
    row = log_row(team, kind="created", permission=None, sequence=5)
    with pytest.raises(Exception):
        with transaction.atomic():
            sql("UPDATE access_accesschangelog SET new_value = 'x' WHERE id = %s", [row.pk])
    with pytest.raises(Exception):
        with transaction.atomic():
            sql("DELETE FROM access_accesschangelog WHERE id = %s", [row.pk])


# --- catalog retirement and reactivation against activation -----------------------------


def test_a_retired_grant_blocks_while_retired_and_passes_when_it_returns(harness, team):
    granted_by_manager(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != DELETE])
    assert code(_activation_error(team)) == BLOCKED  # the manager's own grant is dormant too
    catalog_sync.sync(allow_reactivate=True)
    assert activate(team)().changed and holds(team, DELETE)


def test_a_reactivation_committing_before_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != DELETE])
    activation, gate = hold(harness, activate(team), "_contributor_facts", "before")
    harness.start("sync", lambda: catalog_sync.sync(allow_reactivate=True)).result()
    assert not activation.done.is_set()
    gate.open()
    assert activation.outcome()[1] is None  # it read the catalog as it is now: the grant stands
    assert status(team) == "active"


def test_a_reactivation_committing_after_the_contributors_are_read(harness, team):
    granted_by_manager(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != DELETE])
    activation, gate = hold(harness, activate(team), "_contributor_facts", "after")
    harness.start("sync", lambda: catalog_sync.sync(allow_reactivate=True)).result()
    assert not activation.done.is_set()
    gate.open()
    assert code(activation.outcome()[1]) == BLOCKED  # one snapshot: it saw it retired
    assert status(team) == "pending"


# --- the review snapshot is one snapshot ------------------------------------------------


def snapshot(team):
    return review_pending_access(team["c1"].pk, team["pending"].pk)


def consistent(review):
    """Version and history are the same moment: the entries are exactly 1..version."""
    return [e.sequence for e in review.entries] == list(range(1, review.version + 1))


def test_a_review_neither_waits_for_nor_sees_an_uncommitted_change(harness, team):
    writer, gate = harness.start_paused(
        "writer", lambda: set_permission_override(
            manager(team), team["pending"].pk, OverrideSpec(DELETE, "grant")
        ), services, "_log", when="after",
    )
    # The writer has INSERTed its audit row (sequence 1) and holds the company lock.
    assert sql(
        "SELECT count(*) FROM access_accesschangelog WHERE target_id = %s", [team["pending"].pk]
    )[0][0] == 0  # not visible to anyone else yet
    during = harness.start("reader", lambda: snapshot(team)).result()  # not blocked
    assert (during.version, during.entries) == (0, ())
    gate.open()
    writer.result()
    after = snapshot(team)
    assert after.version == 1 and consistent(after)


def test_every_review_taken_while_writers_commit_is_one_consistent_snapshot(harness, team):
    pk = team["pending"].pk
    codes = ["leads.edit", "leads.view", "leads.create", "support.use", "ai.bot", "ai.notes"]
    calls = [
        (lambda c=c, who=who: set_permission_override(
            Actor.api(team[who]), pk, OverrideSpec(c, "deny")))
        for c, who in zip(codes, ["admin", "admin2"] * 3)
    ]
    start = baseline()
    holder, gate = harness.start_paused("first", calls[0], services, "_log", when="before")
    waiters = [harness.start(f"w{i}", call) for i, call in enumerate(calls[1:])]
    wait_all_blocked(harness, waiters)  # six writers are queued behind one lock

    stop, taken = threading.Event(), []

    def read_until_stopped():
        while not stop.is_set():
            taken.append(snapshot(team))
        taken.append(snapshot(team))  # one after the last commit

    reader = harness.start("reader", read_until_stopped)
    deadline = time.monotonic() + 30
    while not taken:  # the reader is running before any writer is released
        assert time.monotonic() < deadline and not reader.done.is_set()
        time.sleep(0.005)
    gate.open()
    results = [holder.result()] + [w.result() for w in waiters]
    stop.set()
    reader.result()

    versions = [r.version for r in taken]
    assert all(consistent(r) for r in taken), "a review mixed two moments"
    assert versions == sorted(versions)  # time never goes backwards
    assert versions[0] == 0 and versions[-1] == len(calls)
    check_invariants(start, results)
    evidence(f"review snapshots: {len(taken)} taken, versions seen {sorted(set(versions))}")
    # The last version approves; an earlier one from the same run is stale.
    earlier = versions[0]
    assert earlier != taken[-1].version
    with pytest.raises(AccessValidationError) as stale:
        approver(team, "admin2", reviewed=earlier)()
    assert stale.value.code == STALE
    assert approver(team, reviewed=taken[-1].version)().changed
