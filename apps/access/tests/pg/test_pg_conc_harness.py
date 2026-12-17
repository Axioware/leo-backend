"""Stage 7.3: the harness itself must be trustworthy before its results are."""

import pytest
from django.db import transaction

from apps.accounts.models import Company
from config.testdb import captured_target

from .concurrency import HarnessTimeout, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def lock_company(pk, gate=None):
    def run():
        with transaction.atomic():
            Company.objects.select_for_update().get(pk=pk)
            if gate:
                gate.pause()
        return "locked"

    return run


def test_workers_use_distinct_verified_connections(harness):
    def who():
        return sql("SELECT pg_backend_pid(), current_database()")[0]

    one, two = harness.start("a", who), harness.start("b", who)
    main_pid = sql("SELECT pg_backend_pid()")[0][0]
    (pid_a, db_a), (pid_b, db_b) = one.result(), two.result()
    assert len({pid_a, pid_b, main_pid}) == 3
    assert db_a == db_b == captured_target()["expected_name"]


def test_blocking_is_observed(harness, world):
    gate = harness.gate()
    holder = harness.start("holder", lock_company(world["c1"].pk, gate))
    harness.wait_reached(gate, holder)
    waiter = harness.start("waiter", lock_company(world["c1"].pk))
    assert harness.blocked_or_done(waiter, by=holder) == "blocked"
    assert "accounts_company" in harness.waiting_query(waiter)
    gate.open()
    assert holder.result() == waiter.result() == "locked"


def test_timeouts_fire_instead_of_hanging(harness, world):
    gate = harness.gate()
    holder = harness.start("holder", lock_company(world["c1"].pk, gate))
    harness.wait_reached(gate, holder)
    impatient = harness.start("waiter", lock_company(world["c1"].pk), lock_timeout="200ms")
    assert sqlstate(impatient.failure()) == "55P03"  # lock_not_available
    gate.open()
    assert holder.result() == "locked"

    never_opened = harness.gate(wait=0.2)
    stuck = harness.start("stuck", never_opened.pause)
    assert isinstance(stuck.failure(), HarnessTimeout)


def test_close_releases_gates_and_leaves_no_backends(harness, world):
    gate = harness.gate()
    holder = harness.start("holder", lock_company(world["c1"].pk, gate))
    harness.wait_reached(gate, holder)
    waiter = harness.start("waiter", lock_company(world["c1"].pk))
    harness.wait_blocked(waiter, by=holder)
    assert sorted(harness.live_backends()) == sorted([holder.pid, waiter.pid])

    harness.close()

    assert harness.live_backends() == []
    assert holder.result() == waiter.result() == "locked"
