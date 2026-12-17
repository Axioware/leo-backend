"""
Stage 7.3 fix, step 3 (D6): the real sync gives up on its locks after
LOCK_TIMEOUT (each wait) or STATEMENT_TIMEOUT (the whole row-locking statement)
and leaves nothing behind. Most tests shorten them; the production values are
checked separately. Nothing here retries.
"""

import time
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.access import catalog_sync, registry, services
from apps.access.actors import Actor
from apps.access.models import Permission
from apps.access.services import OverrideSpec, set_permission_override
from apps.accounts.models import Company

from .concurrency import evidence, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SHORT = "300ms"
SESSION = ("30s", "15s")  # (statement_timeout, lock_timeout) of every harness worker


def settings():
    return sql(
        "SELECT current_setting('statement_timeout'), current_setting('lock_timeout')"
    )[0]


def shorten(monkeypatch, *, lock="5s", statement="10s"):
    monkeypatch.setattr(catalog_sync, "LOCK_TIMEOUT", lock)
    monkeypatch.setattr(catalog_sync, "STATEMENT_TIMEOUT", statement)


# name: (lock_timeout, statement_timeout, SQLSTATE expected, limit named in the error)
EXPIRY = {
    "lock": (SHORT, "10s", "55P03", SHORT),
    "statement": ("5s", SHORT, "57014", SHORT),
    # As in production (equal values): the statement clock started first.
    "equal": (SHORT, SHORT, "57014", SHORT),
}


def recording(statements):
    """
    Note the two timeouts in force for every statement Django sends. Read on the
    raw connection, so the reading is not itself recorded.
    """

    def wrapper(execute, sql_text, params, many, context):
        raw = context["connection"].connection
        in_force = tuple(
            raw.execute(f"SHOW {name}").fetchone()[0]
            for name in ("statement_timeout", "lock_timeout")
        )
        statements.append((sql_text, in_force))
        return execute(sql_text, params, many, context)

    return connection.execute_wrapper(wrapper)


def rows():
    return list(Permission.objects.order_by("code").values())


def definitions():
    return [d for d in registry.all_definitions() if d.code != "leads.edit"]


@pytest.fixture
def drifted(catalog):
    """A catalog on which a sync must create, update, reactivate and retire."""
    Permission.objects.filter(code="leads.view").delete()
    Permission.objects.filter(code="leads.create").update(name="drifted")
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    plan = catalog_sync.check(definitions())
    assert {a.kind for a in plan.actions if a.kind in catalog_sync.DRIFT_KINDS} == set(
        catalog_sync.DRIFT_KINDS
    )
    return rows()


def hold(harness, statement):
    """A transaction that runs ``statement`` and keeps its locks until released."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql(statement)
            gate.pause()

    worker = harness.start("holder", run)
    harness.wait_reached(gate, worker)
    return worker, gate


ONE_ROW = "SELECT 1 FROM access_permission WHERE code = 'leads.create' {}"


def test_production_timeouts_apply_only_where_intended(harness, drifted):
    statements = []

    def run():
        before = settings()
        with recording(statements):
            catalog_sync.sync(definitions())
        return before, settings()

    assert (catalog_sync.STATEMENT_TIMEOUT, catalog_sync.LOCK_TIMEOUT) == ("10s", "10s")
    assert harness.start("sync", run).result() == (SESSION, SESSION)

    locking = [i for i, (text, _) in enumerate(statements) if "FOR UPDATE" in text]
    assert len(locking) == 1
    (i,) = locking
    assert statements[i][1] == ("10s", "10s")
    # Everything after the restoring statement: the session's own statement
    # timeout again, the lock timeout still in place.
    later = statements[i + 2:-1]
    writes = [text for text, _ in later if text.startswith(("INSERT", "UPDATE"))]
    assert len(writes) >= 4
    assert {in_force for _, in_force in later} == {("30s", "10s")}
    evidence(f"locking statement ran under {statements[i][1]}; {len(writes)} writes under ('30s', '10s')")
    assert not catalog_sync.check(definitions()).has_drift


def test_a_nested_sync_restores_the_callers_timeouts(harness, drifted):
    def run():
        with transaction.atomic():
            catalog_sync.sync(definitions())
            return settings()  # still the same top-level transaction

    assert harness.start("sync", run).result() == SESSION


@pytest.mark.parametrize("kind", EXPIRY)
@pytest.mark.parametrize("mode", ["FOR SHARE", "FOR KEY SHARE", "FOR UPDATE"])
def test_a_held_row_times_the_sync_out_and_nothing_changes(
    harness, drifted, monkeypatch, mode, kind
):
    lock, statement, code, limit = EXPIRY[kind]
    shorten(monkeypatch, lock=lock, statement=statement)
    holder, gate = hold(harness, ONE_ROW.format(mode))

    def run():
        with transaction.atomic():  # the caller's transaction survives the failure
            started = time.monotonic()
            try:
                catalog_sync.sync(definitions())
            except catalog_sync.SyncLockTimeout as exc:
                return exc, time.monotonic() - started, settings()

    error, elapsed, after = harness.start("sync", run).result()
    assert sqlstate(error) == code and isinstance(error.__cause__, OperationalError)
    assert "Re-run" in str(error) and f"within {limit}" in str(error)
    assert 0.3 <= elapsed < 5
    assert after == SESSION
    assert rows() == drifted
    evidence(f"sync blocked by {mode} ({kind}): sqlstate={code} after {elapsed:.2f}s")
    gate.open()
    holder.result()


def test_a_real_override_writer_can_time_the_sync_out(harness, svc, monkeypatch):
    monkeypatch.setattr(catalog_sync, "LOCK_TIMEOUT", SHORT)
    before = rows()
    writer, gate = harness.start_paused(
        "writer",
        lambda: set_permission_override(
            Actor.system(), svc["user"], OverrideSpec("leads.delete", "grant")
        ),
        services, "_log",
    )
    error = harness.start("sync", catalog_sync.sync).failure()
    assert isinstance(error, catalog_sync.SyncLockTimeout)
    assert rows() == before
    gate.open()
    assert writer.result().changed  # the writer is unaffected


def test_a_timeout_after_every_write_rolls_all_of_them_back(harness, drifted, monkeypatch):
    """
    The row locks come first, so the cases above fail before any write. Here a
    real 55P03 is raised after the insert, updates and retirement are done.
    """
    monkeypatch.setattr(catalog_sync, "LOCK_TIMEOUT", SHORT)
    company = Company.objects.create(name="Gamma", slug="gamma")
    holder, gate = hold(
        harness, f"SELECT 1 FROM accounts_company WHERE id = '{company.pk}' FOR UPDATE"
    )
    written = []

    def wait_for_a_held_lock():
        written.append(rows() != drifted and not Permission.objects.get(code="leads.edit").is_active)
        Company.objects.select_for_update().get(pk=company.pk)

    harness.hook(catalog_sync, "apply_plan", "sync", after=wait_for_a_held_lock)
    error = harness.start("sync", lambda: catalog_sync.sync(definitions())).failure()
    assert isinstance(error, catalog_sync.SyncLockTimeout)
    assert written == [True]
    assert rows() == drifted
    gate.open()
    holder.result()


@pytest.mark.parametrize("kind", ["lock", "statement"])
def test_the_command_reports_a_timeout_and_exits_2(harness, drifted, monkeypatch, kind):
    lock, statement, code, _ = EXPIRY[kind]
    shorten(monkeypatch, lock=lock, statement=statement)
    holder, gate = hold(harness, ONE_ROW.format("FOR SHARE"))
    error = harness.start(
        "command", lambda: call_command("sync_permissions", stdout=StringIO())
    ).failure()
    assert isinstance(error, CommandError) and error.returncode == 2
    assert sqlstate(error) == code
    message = str(error)
    assert "Could not acquire the required locks" in message
    assert "nothing was changed" in message and "Re-run" in message
    assert rows() == drifted
    evidence(f"command message: {message}")
    gate.open()
    holder.result()


# 57014 here comes from a statement other than the locking one.
@pytest.mark.parametrize("code", ["40P01", "57014"])
def test_other_database_errors_are_not_reported_as_a_timeout(harness, drifted, code):
    calls = []

    def raise_it():
        calls.append(1)
        sql(f"DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '{code}'; END $$")

    harness.hook(catalog_sync, "apply_plan", "sync", after=raise_it)
    error = harness.start("sync", lambda: catalog_sync.sync(definitions())).failure()
    assert not isinstance(error, catalog_sync.SyncLockTimeout)
    assert sqlstate(error) == code
    assert calls == [1]  # no retry
    assert rows() == drifted


@pytest.mark.parametrize("statement", ["3500ms", "0"], ids=["bounded", "control_unbounded"])
def test_overlapping_holders_cannot_stretch_the_wait_past_the_statement_timeout(
    harness, drifted, monkeypatch, statement
):
    """
    Three transactions take over from each other on one row. No single wait
    reaches the 2 s lock timeout, but together they exceed 3.5 s. Without a
    statement timeout ("0", the control) the sync waits them all out.
    The sleeps are the subject of the test: they are the lengths of the waits.
    """
    shorten(monkeypatch, lock="2s", statement=statement)
    holder = ONE_ROW.format("FOR SHARE")
    first, first_gate = hold(harness, holder)

    def run():
        started = time.monotonic()
        try:
            catalog_sync.sync(definitions())
            error = None
        except catalog_sync.SyncLockTimeout as exc:
            error = exc
        return error, time.monotonic() - started

    sync = harness.start("sync", run)
    harness.wait_blocked(sync, by=first)
    second, second_gate = hold(harness, holder)  # joins the row ahead of the sync
    time.sleep(1.3)
    first_gate.open()
    harness.wait_blocked(sync, by=second)
    third, third_gate = hold(harness, holder)
    time.sleep(1.3)
    second_gate.open()
    harness.wait_blocked(sync, by=third)

    if statement == "0":
        time.sleep(1.3)
        third_gate.open()
        error, elapsed = sync.result()
        assert error is None and elapsed > 3.5
        assert rows() != drifted
    else:
        error, elapsed = sync.result()  # gives up while the third still holds on
        assert not third.done.is_set()
        assert sqlstate(error) == "57014" and 3.5 <= elapsed < 5
        assert rows() == drifted
        third_gate.open()
    evidence(f"overlapping holders, statement_timeout={statement}: "
             f"sqlstate={sqlstate(error) if error else None} after {elapsed:.2f}s")
    first.result(), second.result(), third.result()


def test_check_is_read_only_and_does_not_wait(harness, drifted):
    holder, gate = hold(harness, "SELECT 1 FROM access_permission FOR UPDATE")

    def run():
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            sql("SET TRANSACTION READ ONLY")  # any write or row lock would now fail
            plan = catalog_sync.check(definitions())
            timeouts = settings()
        statements = [q["sql"] for q in ctx.captured_queries]
        return plan.has_drift, timeouts, statements

    has_drift, timeouts, statements = harness.start("check", run).result()
    assert has_drift and timeouts == SESSION
    assert not holder.done.is_set()
    assert not any("set_config" in s or "FOR UPDATE" in s for s in statements)
    assert rows() == drifted
    gate.open()
    holder.result()
