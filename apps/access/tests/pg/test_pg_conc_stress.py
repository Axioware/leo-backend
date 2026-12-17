"""
Stage 7.3: repeated barrier-released races. These do not force an interleaving;
they check that the invariants hold in whatever order PostgreSQL chooses.

Deadlock retry is switched off (conftest), so any lock-order fault shows as an error.
"""

import collections
import threading
import time

import pytest
from django.db import DatabaseError

from apps.access import catalog_sync, registry
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts.models import CompanyMembership

from .concurrency import WAIT, baseline, check_invariants, evidence, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

ROUNDS = 20
SYSTEM = Actor.system()


def together(harness, *calls):
    """Start the calls at the same moment; returns [(value, error)]."""
    barrier = threading.Barrier(len(calls), timeout=WAIT)

    def released(call):
        def run():
            barrier.wait()
            return call()

        return run

    workers = [harness.start(f"w{i}", released(c)) for i, c in enumerate(calls)]
    return [w.outcome() for w in workers]


def test_stress_admins_demoting_each_other(harness, svc):
    admin, admin2 = svc["admin"], svc["admin2"]
    winners = collections.Counter()
    for _ in range(ROUNDS):
        CompanyMembership.objects.filter(pk__in=[admin.pk, admin2.pk]).update(access_level="admin")
        start = baseline()
        outcomes = together(
            harness,
            lambda: change_access_level(SYSTEM, admin, "user"),
            lambda: change_access_level(SYSTEM, admin2, "user"),
        )
        results = [v for v, e in outcomes if e is None]
        errors = [e for _, e in outcomes if e is not None]
        assert len(results) == len(errors) == 1, errors
        assert isinstance(errors[0], AccessValidationError) and errors[0].code == "last_admin"
        winners["first" if outcomes[0][1] is None else "second"] += 1
        check_invariants(start, results)
    evidence(f"stress admins rounds={ROUNDS} winners={dict(winners)}")


def test_stress_override_writes_on_one_member(harness, svc):
    target = svc["user"]
    endings = collections.Counter()
    for _ in range(ROUNDS):
        MembershipPermission.objects.filter(membership=target).delete()
        start = baseline()
        outcomes = together(
            harness,
            lambda: set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "grant")),
            lambda: set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "deny")),
        )
        assert [e for _, e in outcomes if e] == []
        check_invariants(start, [v for v, _ in outcomes])
        endings[MembershipPermission.objects.get(membership=target).effect] += 1
    evidence(f"stress overrides rounds={ROUNDS} final_effects={dict(endings)}")


def test_stress_concurrent_syncs(harness, catalog):
    tally = collections.Counter()
    for round_no in range(ROUNDS):
        if round_no % 2:  # a missing row: the two runs can race on the INSERT
            Permission.objects.filter(code="leads.view").delete()
        else:  # a changed row
            Permission.objects.filter(code="leads.view").update(name="drifted")
        outcomes = together(harness, catalog_sync.sync, catalog_sync.sync)
        errors = [e for _, e in outcomes if e is not None]
        assert len(errors) <= 1, errors
        for error in errors:  # only the documented "re-run" failures
            assert isinstance(error, DatabaseError) and sqlstate(error) == "23505", error
        tally["one_refused" if errors else "both_succeeded"] += 1
        assert not catalog_sync.check().has_drift
        assert Permission.objects.count() == len(registry.all_definitions())
    evidence(f"stress sync rounds={ROUNDS} {dict(tally)}")


def test_stress_writers_in_two_companies_and_sync(harness, svc):
    """
    Opposite code orders in two companies, against a sync that alternates between
    updating the written rows and retiring one of them. The retiring sync starts
    progressively later (0 to 45 ms) so that writers get in first in some rounds;
    this only varies the order, no assertion depends on the timing.
    """
    one, two = svc["user"], svc["other"]
    codes = ("activity.view", "dialer.use", "leads.delete", "support.use")
    without_dialer = [d for d in registry.all_definitions() if d.code != "dialer.use"]
    tally = collections.Counter()

    def writer(target, order):
        specs = [OverrideSpec(code, "deny") for code in order]
        return lambda: set_permission_overrides(SYSTEM, target, specs)

    for round_no in range(ROUNDS):
        MembershipPermission.objects.all().delete()
        catalog_sync.sync()  # restores anything the last round retired
        retiring = bool(round_no % 2)
        if round_no % 4 >= 2:  # every other pair: existing override rows as well
            set_permission_override(SYSTEM, one, OverrideSpec("support.use", "deny"))
            set_permission_override(SYSTEM, two, OverrideSpec("activity.view", "deny"))
        if retiring:
            def run_sync(delay=(round_no // 2) * 0.005):
                time.sleep(delay)
                return catalog_sync.sync(without_dialer)
        else:
            Permission.objects.filter(code__in=codes).update(description="drifted")
            run_sync = catalog_sync.sync
        start = baseline()
        outcomes = together(harness, writer(one, codes), writer(two, codes[::-1]), run_sync)

        (*writes, (plan, sync_error)) = outcomes
        assert sync_error is None, sync_error
        for value, error in writes:
            if error is None:
                tally["write_applied"] += 1
                continue
            assert retiring, error
            assert isinstance(error, AccessValidationError) and error.code == "permission_retired"
            tally["write_refused_retired"] += 1
        check_invariants(start, [v for v, e in writes if e is None])
        if retiring:
            (action,) = plan.of(catalog_sync.RETIRE)
            stored = MembershipPermission.objects.filter(permission__code="dialer.use").count()
            assert action.overrides == stored, "the sync missed a concurrent override"
    evidence(f"stress cross-company+sync rounds={ROUNDS} {dict(tally)}")
