"""Stage 7.3: sync_permissions against itself, the override services and readers."""

from dataclasses import replace
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from apps.access import catalog_sync, registry, resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import MembershipPermission, Permission
from apps.access.services import OverrideSpec, set_permission_override
from apps.accounts.models import CompanyMembership

from .concurrency import baseline, check_invariants, evidence, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()


def without(code):
    return [d for d in registry.all_definitions() if d.code != code]


def command():
    out = StringIO()
    call_command("sync_permissions", stdout=out)
    return out.getvalue()


def write(target, code, effect, value=""):
    return lambda: set_permission_override(SYSTEM, target, OverrideSpec(code, effect, value))


def paused_sync(harness, fn=catalog_sync.sync):
    """A sync holding its row locks with its writes done but not committed."""
    return harness.start_paused("sync-a", fn, catalog_sync, "apply_plan")


def test_two_syncs_on_an_empty_catalog(harness, catalog):
    Permission.objects.all().delete()
    a, gate = paused_sync(harness)
    b = harness.start("sync-b", command)
    harness.wait_blocked(b, by=a)
    gate.open()
    a.result()
    error = b.failure()
    assert isinstance(error, CommandError) and error.returncode == 2
    assert "Re-run" in str(error)
    assert Permission.objects.count() == len(registry.all_definitions())
    assert not catalog_sync.check().has_drift


def test_two_syncs_with_drift(harness, catalog):
    Permission.objects.filter(code="leads.view").update(name="drifted")
    a, gate = paused_sync(harness)
    b = harness.start("sync-b", catalog_sync.sync)
    harness.wait_blocked(b, by=a)
    gate.open()
    assert a.result().has_drift
    assert not b.result().has_drift  # rebuilt its plan from the committed rows
    assert not catalog_sync.check().has_drift


def test_check_does_not_wait_for_a_running_sync(harness, catalog):
    Permission.objects.filter(code="leads.view").update(name="drifted")
    a, gate = paused_sync(harness)
    b = harness.start("check", catalog_sync.check)
    assert b.result().has_drift  # the committed state, without waiting
    assert not a.done.is_set()
    gate.open()
    a.result()


def test_sync_waits_for_a_writer_changing_an_existing_override(harness, svc):
    target = svc["user"]
    write(target, "leads.delete", "grant")()
    a, gate = harness.start_paused("writer", write(target, "leads.delete", "deny"), services, "_log")
    b = harness.start("sync", catalog_sync.sync)
    harness.wait_blocked(b, by=a)
    gate.open()
    assert a.result().changed
    assert not b.result().blocked


def test_retirement_counts_an_uncommitted_new_override(harness, svc):
    """P3a regression: the sync waits for the writer and counts its override."""
    target = svc["user"]
    writer, gate = harness.start_paused(
        "writer", write(target, "leads.delete", "grant"), services, "_log"
    )
    sync = harness.start("sync", lambda: catalog_sync.sync(without("leads.delete")))
    state = harness.blocked_or_done(sync, by=writer)
    assert state == "blocked"
    gate.open()
    assert writer.result().changed
    plan = sync.result()
    (action,) = plan.of(catalog_sync.RETIRE)
    stored = MembershipPermission.objects.filter(permission__code="leads.delete").count()
    assert stored == 1
    evidence(f"P3a sync={state} reported_overrides={action.overrides} stored_overrides={stored}")
    assert action.overrides == 1


def test_reactivation_stays_blocked_after_a_racing_override(harness, svc):
    target = svc["user"]
    writer, gate = harness.start_paused(
        "writer", write(target, "leads.delete", "grant"), services, "_log"
    )
    sync = harness.start("sync", lambda: catalog_sync.sync(without("leads.delete")))
    harness.blocked_or_done(sync, by=writer)
    gate.open()
    writer.result()
    sync.result()
    member = CompanyMembership.objects.get(pk=target.pk)
    assert resolver.has_perm(member, "leads.delete") is False  # dormant

    (blocked,) = catalog_sync.sync().blocked
    assert (blocked.code, blocked.blocked, blocked.overrides) == (
        "leads.delete", catalog_sync.DORMANT_OVERRIDES, 1,
    )


def test_incompatible_choices_cannot_slip_past_an_uncommitted_override(harness, svc):
    """P3b regression: refused, as it is once the override is committed."""
    target = svc["user"]
    renamed = [
        replace(d, choices=("own", "everyone"), admin="everyone", read_only="everyone")
        if d.code == "leads.scope" else d
        for d in registry.all_definitions()
    ]
    writer, gate = harness.start_paused(
        "writer", write(target, "leads.scope", "grant", "all"), services, "_log"
    )
    sync = harness.start("sync", lambda: catalog_sync.sync(renamed))
    state = harness.blocked_or_done(sync, by=writer)
    assert state == "blocked"
    gate.open()
    assert writer.result().changed
    plan = sync.result()
    choices = Permission.objects.get(code="leads.scope").choices
    value = MembershipPermission.objects.get(permission__code="leads.scope").value
    evidence(
        f"P3b sync={state} blocked={[a.blocked for a in plan.blocked]} "
        f"catalog_choices={choices} stored_value={value!r}"
    )
    assert [a.blocked for a in plan.blocked] == [catalog_sync.INCOMPATIBLE_CHANGE]
    assert value in choices


def test_readers_see_the_old_state_until_the_sync_commits(harness, svc):
    target = svc["user"]
    write(target, "leads.delete", "grant")()
    a, gate = paused_sync(harness, lambda: catalog_sync.sync(without("leads.delete")))

    def allowed():
        return resolver.has_perm(CompanyMembership.objects.get(pk=target.pk), "leads.delete")

    assert allowed() is True
    gate.open()
    a.result()
    assert allowed() is False


def test_a_write_after_a_committed_retirement_is_refused(harness, svc):
    harness.start("sync", lambda: catalog_sync.sync(without("leads.delete"))).result()
    start = baseline()
    error = harness.start("writer", write(svc["user"], "leads.delete", "grant")).failure()
    assert isinstance(error, AccessValidationError) and error.code == "permission_retired"
    check_invariants(start, [])


def test_sync_and_a_writer_with_two_codes_do_not_deadlock(harness, svc):
    """
    P2b regression. The writer holds an existing override on a late code
    (support.use) and adds an early one (activity.view); the sync locks codes in
    order.
    """
    target = svc["user"]
    write(target, "support.use", "deny")()
    writer, gate = harness.start_paused(
        "writer", write(target, "activity.view", "deny"), services, "_log"
    )
    sync = harness.start("sync", catalog_sync.sync)
    harness.wait_blocked(sync, by=writer)
    gate.open()
    errors = {w.name: w.outcome()[1] for w in (writer, sync)}
    states = {name: sqlstate(e) for name, e in errors.items() if e}
    evidence(f"P2b errors={states}")
    assert errors == {"writer": None, "sync": None}
    assert MembershipPermission.objects.filter(
        membership=target, permission__code="activity.view"
    ).count() == 1
    assert not catalog_sync.check().has_drift
