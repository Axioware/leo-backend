"""
Access changes against a catalog sync, on separate connections. A level change
takes no permission locks, so a sync can commit at any point inside it; an
override write is open to the same until it locks the changed codes. The
permission check and the grant limit must still see one catalog state: every
"allowed" has to match the change running wholly before or wholly after the sync.
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied
from apps.access.models import MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership

from .concurrency import baseline, check_invariants, evidence

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()


def without(*codes):
    return [d for d in registry.all_definitions() if d.code not in codes]


def retire(code):
    return lambda: catalog_sync.sync(without(code))


def override_rows(member):
    return list(
        MembershipPermission.objects.filter(membership=member).order_by("pk").values()
    )


def assert_resolver_rules(member):
    member = CompanyMembership.objects.get(pk=member.pk)
    values = resolver.get_effective(member).values
    retired = set(Permission.objects.filter(is_active=False).values_list("code", flat=True))
    for d in registry.all_definitions():
        if member.access_level == "read_only" and not d.read_only_safe:
            assert values[d.code] == d.lowest, d.code
        if d.code in retired:  # any override is ignored
            assert values[d.code] == d.baseline(member.access_level), d.code


def pause_after_read(harness, number, call):
    """Pause the level change after its ``number``-th read of override rows."""
    gate, seen = harness.gate(), []

    def after():
        seen.append(1)
        if len(seen) == number:
            gate.pause()

    harness.hook(services, "_override_rows", "level", after=after)
    worker = harness.start("level", call)
    harness.wait_reached(gate, worker)
    return worker, gate


ACTORS = {
    "system": lambda svc: SYSTEM,
    "admin": lambda svc: Actor.api(svc["admin"]),
    "manager": lambda svc: Actor.api(svc["manager"]),
}


@pytest.mark.parametrize("actor", ACTORS)
def test_an_open_level_change_does_not_block_a_sync(harness, svc, actor):
    target = svc["ro"]
    start = baseline()
    change, gate = harness.start_paused(
        "level", lambda: change_access_level(ACTORS[actor](svc), target, "user"), services, "_log"
    )
    plan = harness.start("sync", retire("leads.delete")).result()  # while still open
    assert not plan.blocked and not change.done.is_set()
    gate.open()
    check_invariants(start, [change.result()])
    assert_resolver_rules(target)


@pytest.mark.parametrize("actor", ACTORS)
def test_an_open_sync_does_not_block_a_level_change(harness, svc, actor):
    target = svc["ro"]
    start = baseline()
    sync, gate = harness.start_paused("sync", retire("leads.delete"), catalog_sync, "apply_plan")
    result = harness.start(
        "level", lambda: change_access_level(ACTORS[actor](svc), target, "user")
    ).result()
    assert not sync.done.is_set()
    gate.open()
    sync.result()
    check_invariants(start, [result])
    assert_resolver_rules(target)


# One permission changes state while the change is open, after its read.
@pytest.mark.parametrize("effect", ["grant", "deny"])
def test_one_retirement_mid_change_leaves_consistent_data(harness, svc, effect):
    target, manager = svc["ro"], svc["manager"]
    # support.use: read-only safe, and the manager holds it, so no order refuses.
    set_permission_override(SYSTEM, target, OverrideSpec("support.use", effect))
    kept = override_rows(target)
    start = baseline()
    change, gate = pause_after_read(
        harness, 1, lambda: change_access_level(Actor.api(manager), target, "user")
    )
    harness.start("sync", retire("support.use")).result()
    gate.open()
    result = change.result()
    (entry,) = result.log_entries
    assert (entry.kind, entry.old_value, entry.new_value, entry.permission_id) == (
        "access_level", "read_only", "user", None,
    )
    assert override_rows(target) == kept  # a level change never touches overrides
    check_invariants(start, [result])
    assert_resolver_rules(target)
    evidence(f"level change vs retirement ({effect}): ok")


# --- one catalog state per decision ------------------------------------------


def outcome_of(call):
    try:
        call()
        return "allowed"
    except AccessDenied as exc:
        return exc.code


def has(member, code):
    return resolver.has_perm(CompanyMembership.objects.get(pk=member.pk), code)


def assert_race(start, worker, expected):
    """Finish the paused change; audit rows must match what happened."""
    result, error = worker.outcome()
    outcome = "allowed" if error is None else getattr(error, "code", repr(error))
    evidence(f"raced outcome: {outcome} (expected {expected})")
    assert outcome == expected
    check_invariants(start, [result] if error is None else [])
    if error is None:
        assert len(result.log_entries) == 1


def test_no_false_refusal_when_a_sync_commits_mid_change(harness, svc):
    """Allowed before the sync and allowed after it, so it must be allowed."""
    target, manager = svc["ro"], svc["manager"]
    for member in (target, manager):
        set_permission_override(SYSTEM, member, OverrideSpec("leads.create", "deny"))
    catalog_sync.sync(without("leads.create"))  # both denies are now dormant
    start = baseline()

    change, gate = pause_after_read(
        harness, 1, lambda: change_access_level(Actor.api(manager), target, "user")
    )
    harness.start("sync", lambda: catalog_sync.sync(allow_reactivate=True)).result()
    gate.open()
    assert_race(start, change, "allowed")
    assert_resolver_rules(target)


def test_no_grant_beyond_the_managers_own_when_a_sync_commits_mid_change(harness, svc):
    """Refused before the sync AND after it, so it must be refused."""
    target, manager = svc["ro"], svc["manager"]
    change_access_level(SYSTEM, target, "user")
    set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "grant"))
    change_access_level(SYSTEM, target, "read_only")  # the grant is retained
    set_permission_override(SYSTEM, manager, OverrideSpec("leads.create", "deny"))
    catalog_sync.sync(without("leads.delete"))

    # One sync: retire leads.create, reactivate leads.delete.
    def swap():
        return catalog_sync.sync(without("leads.create"), allow_reactivate=True)

    def change():
        change_access_level(Actor.api(manager), target, "user")

    assert outcome_of(change) == "exceeds_grant_ceiling"  # change, then sync
    swap()
    assert outcome_of(change) == "exceeds_grant_ceiling"  # sync, then change
    catalog_sync.sync(without("leads.delete"), allow_reactivate=True)  # start state
    start = baseline()

    worker, gate = pause_after_read(harness, 1, change)
    harness.start("sync", swap).result()
    gate.open()
    assert_race(start, worker, "exceeds_grant_ceiling")
    assert has(target, "leads.delete") is False
    assert has(manager, "leads.delete") is False


# The sync retires team.manage_access (the manager loses the right to act) and
# leads.create (the manager's deny of it goes dormant). Before the sync the change
# is over the limit; after it the manager may not act at all.
PERMISSION_SWAP = ("team.manage_access", "leads.create")

WRITES = {
    "level_change": ("ro", lambda actor, t: change_access_level(actor, t, "user")),
    "override_write": (
        "user",
        lambda actor, t: clear_permission_override(actor, t, "leads.create"),
    ),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_sync_after_the_permission_check_cannot_lift_the_limit(harness, svc, write):
    who, call = WRITES[write]
    target, manager = svc[who], svc["manager"]
    set_permission_override(SYSTEM, manager, OverrideSpec("leads.create", "deny"))
    if write == "override_write":
        set_permission_override(SYSTEM, target, OverrideSpec("leads.create", "deny"))

    def change():
        call(Actor.api(manager), target)

    def swap():
        return catalog_sync.sync(without(*PERMISSION_SWAP))

    assert outcome_of(change) == "exceeds_grant_ceiling"  # change, then sync
    swap()
    assert outcome_of(change) == "not_authorized"  # sync, then change
    catalog_sync.sync(allow_reactivate=True)  # start state
    start = baseline()
    kept = override_rows(target)

    # Pause after the first permission check only.
    gate, seen = harness.gate(), []

    def after():
        seen.append(1)
        if len(seen) == 1:
            gate.pause()

    harness.hook(services, "_authorize", "change", after=after)
    worker = harness.start("change", change)
    harness.wait_reached(gate, worker)
    harness.start("sync", swap).result()
    gate.open()
    # A level change has already read its one state (before the sync). An
    # override write reads again after locking the codes (after the sync).
    expected = "exceeds_grant_ceiling" if write == "level_change" else "not_authorized"
    assert_race(start, worker, expected)
    assert override_rows(target) == kept
    if write == "override_write":
        catalog_sync.sync(allow_reactivate=True)
        assert has(target, "leads.create") is False  # the deny is still in force


# A level change reads once. An override write reads for the early check, locks
# its rows (FOR UPDATE), then reads once more after locking the codes.
@pytest.mark.parametrize("write, reads", [("level_change", 1), ("override_write", 3)])
def test_a_limited_managers_decision_uses_a_single_read(svc, write, reads):
    who, call = WRITES[write]
    target, manager = svc[who], svc["manager"]
    if write == "override_write":
        set_permission_override(SYSTEM, target, OverrideSpec("leads.create", "deny"))
    with CaptureQueriesContext(connection) as queries:
        call(Actor.api(manager), target)
    selects = [
        q["sql"] for q in queries
        if q["sql"].startswith("SELECT") and 'FROM "access_membershippermission"' in q["sql"]
    ]
    assert len(selects) == reads, "\n".join(selects)
