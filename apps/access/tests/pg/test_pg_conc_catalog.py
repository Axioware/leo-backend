"""
Stage 7.3 fix, step 2 (P2/P3): override writers share-lock the permission rows
they write and validate against what they find there.
"""

from dataclasses import replace

import pytest
from django.db import transaction

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, JobRole

from .concurrency import baseline, check_invariants, evidence

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()


def grant(target, code, value=""):
    return lambda: set_permission_override(SYSTEM, target, OverrideSpec(code, "grant", value))


def changed(code, **fields):
    return [replace(d, **fields) if d.code == code else d for d in registry.all_definitions()]


def paused_writer(harness, call):
    return harness.start_paused("writer", call, services, "_log")


def plain_update(code, **fields):
    """A catalog write that does NOT take FOR UPDATE first, unlike the sync."""
    return lambda: Permission.objects.filter(code=code).update(**fields)


@pytest.mark.parametrize(
    "fields", [{"is_active": False}, {"choices": ["own"]}], ids=["is_active", "choices"]
)
def test_a_plain_catalog_update_waits_for_an_override_writer(harness, svc, fields):
    writer, gate = paused_writer(harness, grant(svc["user"], "leads.scope", "all"))
    update = harness.start("update", plain_update("leads.scope", **fields))
    harness.wait_blocked(update, by=writer)
    gate.open()
    assert writer.result().changed
    assert update.result() == 1


def test_control_key_share_would_not_hold_back_a_catalog_update(harness, svc, monkeypatch):
    """Proves the test above distinguishes FOR SHARE from the weaker lock."""

    def key_share(codes):
        rows = Permission.objects.raw(
            "SELECT * FROM access_permission WHERE code = ANY(%s) ORDER BY code FOR KEY SHARE",
            [list(codes)],
        )
        return {p.code: p for p in rows}

    monkeypatch.setattr(services, "_lock_permissions", key_share)
    writer, gate = paused_writer(harness, grant(svc["user"], "leads.scope", "all"))
    update = harness.start("update", plain_update("leads.scope", is_active=False))
    assert harness.blocked_or_done(update, by=writer) == "done"
    gate.open()
    writer.result()


def test_a_writer_waits_for_a_plain_catalog_update_and_sees_it(harness, svc):
    start = baseline()
    gate = harness.gate()

    def retire():
        with transaction.atomic():
            plain_update("leads.delete", is_active=False)()
            gate.pause()

    a = harness.start("update", retire)
    harness.wait_reached(gate, a)
    b = harness.start("writer", grant(svc["user"], "leads.delete"))
    harness.wait_blocked(b, by=a)
    gate.open()
    a.result()
    assert b.failure().code == "permission_retired"
    check_invariants(start, [])


# name: (definitions the sync applies, member, code, value, expected refusal)
BEHIND_SYNC = {
    "retired": (
        [d for d in registry.all_definitions() if d.code != "leads.delete"],
        "user", "leads.delete", "", "permission_retired",
    ),
    "choice_removed": (
        changed("leads.scope", choices=("own", "everyone"), admin="everyone",
                read_only="everyone"),
        "user", "leads.scope", "all", "invalid_override_value",
    ),
    "kind_changed": (
        changed("leads.delete", kind=registry.CHOICE, choices=("no", "yes"), admin="yes",
                user="no", read_only="no"),
        "user", "leads.delete", "", "invalid_override_value",
    ),
    "now_admin_only": (
        changed("leads.delete", admin_only=True),
        "user", "leads.delete", "", "permission_admin_only",
    ),
    "no_longer_read_only_safe": (
        changed("leads.view", read_only_safe=False, read_only=False),
        "ro", "leads.view", "", "read_only_clamp",
    ),
}


@pytest.mark.parametrize("name", BEHIND_SYNC)
def test_a_writer_waiting_behind_a_sync_validates_against_the_new_catalog(harness, svc, name):
    """The writer's registry is still the old one: only the locked row can refuse."""
    definitions, member, code, value, refusal = BEHIND_SYNC[name]
    start = baseline()
    sync, gate = harness.start_paused(
        "sync", lambda: catalog_sync.sync(definitions), catalog_sync, "apply_plan"
    )
    writer = harness.start("writer", grant(svc[member], code, value))
    harness.wait_blocked(writer, by=sync)
    assert "FOR SHARE" in harness.waiting_query(writer)
    gate.open()
    assert not sync.result().blocked
    error = writer.failure()
    assert isinstance(error, AccessValidationError) and error.code == refusal
    evidence(f"writer behind sync {name}: {error.code}")
    check_invariants(start, [])


def test_clearing_behind_a_retirement_is_still_allowed(harness, svc):
    target = svc["user"]
    grant(target, "leads.delete")()
    start = baseline()
    sync, gate = harness.start_paused(
        "sync",
        lambda: catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"]),
        catalog_sync, "apply_plan",
    )
    writer = harness.start(
        "writer", lambda: clear_permission_override(SYSTEM, target, "leads.delete")
    )
    harness.wait_blocked(writer, by=sync)
    gate.open()
    (action,) = sync.result().of(catalog_sync.RETIRE)
    assert action.overrides == 1  # counted before the writer removed it
    result = writer.result()
    assert not MembershipPermission.objects.filter(membership=target).exists()
    check_invariants(start, [result])


def test_a_row_referencing_the_company_does_not_wait_for_an_access_change(harness, svc):
    """D2: FOR NO KEY UPDATE on the company leaves foreign-key checks alone."""
    writer, gate = paused_writer(
        harness, lambda: change_access_level(SYSTEM, svc["user"], "read_only")
    )
    other = harness.start(
        "insert", lambda: JobRole.objects.create(company=svc["c1"], name="New", slug="new")
    )
    other.result()
    assert not writer.done.is_set()
    gate.open()
    writer.result()


def without(code):
    return [d for d in registry.all_definitions() if d.code != code]


# A sync changes the state of a RETAINED (unchanged, so unlocked) override while
# the writer is between its first read of the overrides and the grant-limit check.
# name: (retained code, its effect, retired before the writer starts?, value seen)
MID_WRITE = {
    # A retained grant is retired. Retired overrides count as in force (Stage
    # 8.1), so both sides see the grant and the sync cannot change the verdict.
    "retirement": ("leads.delete", "grant", False, True),
    # A retained deny is reactivated. Stale "retired" after, fresh "active"
    # before, would look like the writer lifting the deny on support.use.
    "reactivation": ("support.use", "deny", True, False),
}


@pytest.mark.parametrize("name", MID_WRITE)
def test_a_sync_committing_mid_write_does_not_trip_the_grant_limit(
    harness, svc, monkeypatch, name
):
    code, effect, retired_first, expected = MID_WRITE[name]
    target, manager = svc["user"], svc["manager"]  # a User with team.manage_access
    set_permission_override(SYSTEM, target, OverrideSpec(code, effect))
    if effect == "deny":  # so that the manager does not hold it either
        set_permission_override(SYSTEM, manager, OverrideSpec(code, "deny"))
    assert not resolver.has_perm(manager, code)  # a gain would exceed the ceiling
    if retired_first:
        catalog_sync.sync(without(code))
    retained = MembershipPermission.objects.filter(membership=target, permission__code=code)
    kept = retained.values("effect", "value", "granted_by_id", "updated_at").get()
    start = baseline()

    seen, real_ceiling = [], services._assert_ceiling

    def recording_ceiling(ctx, before, after):
        seen.append((before[code], after[code]))
        return real_ceiling(ctx, before, after)

    monkeypatch.setattr(services, "_assert_ceiling", recording_ceiling)

    # 1. The writer has locked its rows and read the old state of ``code``.
    writer, gate = harness.start_paused(
        "writer",
        lambda: set_permission_override(
            Actor.api(manager), target, OverrideSpec("leads.view", "deny")
        ),
        services, "_lock_permissions", when="before",
    )
    # 2. The sync runs AND COMMITS while the writer is paused.
    sync = harness.start(
        "sync",
        lambda: catalog_sync.sync(allow_reactivate=True)
        if retired_first else catalog_sync.sync(without(code)),
    )
    plan = sync.result()
    assert not writer.done.is_set() and not seen
    assert Permission.objects.get(code=code).is_active is retired_first
    # 3. The writer goes on: lock, fresh read, grant-limit check, write, commit.
    gate.open()
    result = writer.result()

    kind = catalog_sync.REACTIVATE if retired_first else catalog_sync.RETIRE
    (action,) = plan.of(kind)
    assert (action.code, action.blocked) == (code, "")
    assert action.overrides == (2 if effect == "deny" else 1)
    assert seen == [(expected, expected)]  # one view on both sides of the check

    assert retained.values("effect", "value", "granted_by_id", "updated_at").get() == kept
    new = MembershipPermission.objects.get(membership=target, permission__code="leads.view")
    assert (new.effect, new.value, new.granted_by_id) == ("deny", "", manager.pk)
    assert MembershipPermission.objects.filter(membership=target).count() == 2
    (entry,) = result.log_entries
    entry.refresh_from_db()
    assert (entry.kind, entry.permission.code, entry.old_value, entry.new_value) == (
        "deny", "leads.view", "", "deny",
    )
    assert (entry.source, entry.actor_id, entry.target_id, entry.operator_id) == (
        "api", manager.pk, target.pk, None,
    )
    check_invariants(start, [result])  # exactly that one row, and replay matches
    member = CompanyMembership.objects.get(pk=target.pk)
    assert resolver.has_perm(member, "leads.view") is False
    assert resolver.has_perm(member, code) is False
    evidence(f"mid-write {name}: ceiling saw {code} before/after={seen[0]}")
