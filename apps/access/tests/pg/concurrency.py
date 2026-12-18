"""
Harness for the Stage 7.3 PostgreSQL concurrency tests.

* A worker is a thread with its OWN Django connection, which is verified against
  the captured test target before the worker does anything, and given lock and
  statement timeouts so nothing can hang.
* A Gate pauses a worker at a chosen point. Hooks put a gate (or a failure) in
  front of or behind a module-level function for ONE named worker only.
* "B is blocked by A" is observed with pg_blocking_pids(), never assumed from a
  sleep.
* close() releases every gate, joins the workers, terminates only backends this
  harness opened and verifies that none of them is left.
"""

import threading
import time

from django.db import connection, connections

from apps.access.models import AccessChangeLog, MembershipPermission
from apps.accounts.models import CompanyMembership, MembershipJobRole
from config.testdb import UnsafeTarget, captured_target, check_live_target

WAIT = 20  # seconds: gates, joins and block detection
LOCK_TIMEOUT = "15s"  # above deadlock_timeout, so deadlocks surface as 40P01
STATEMENT_TIMEOUT = "30s"
APPLICATION_NAME = "leo73"


class HarnessError(Exception):
    pass


class HarnessTimeout(HarnessError):
    pass


def evidence(*parts):
    print("EVIDENCE", *parts)


def sqlstate(exc):
    """SQLSTATE of a database error, through Django's wrapper; else None."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        code = getattr(exc, "sqlstate", None)
        if code:
            return code
        exc = exc.__cause__ or exc.__context__
    return None


def sql(statement, params=None):
    """Run on the calling thread's connection; returns rows if there are any."""
    with connection.cursor() as cur:
        cur.execute(statement, params)
        return cur.fetchall() if cur.description else []


class Gate:
    def __init__(self, wait=WAIT):
        self.reached = threading.Event()
        self.release = threading.Event()
        self.wait = wait

    def pause(self):
        """Called by the worker."""
        self.reached.set()
        if not self.release.wait(self.wait):
            raise HarnessTimeout("gate was never opened")

    def open(self):
        self.release.set()


class Worker(threading.Thread):
    def __init__(self, name, fn, lock_timeout):
        super().__init__(name=name, daemon=True)
        self.fn = fn
        self.lock_timeout = lock_timeout
        self.pid = None
        self.value = None
        self.error = None
        self.retrieved = False
        self.ready = threading.Event()
        self.done = threading.Event()

    def run(self):
        try:
            with connection.cursor() as cur:
                problems = check_live_target(cur, **captured_target())
                if problems:
                    raise UnsafeTarget("; ".join(problems))
                cur.execute("SELECT set_config('lock_timeout', %s, false)", [self.lock_timeout])
                cur.execute("SELECT set_config('statement_timeout', %s, false)", [STATEMENT_TIMEOUT])
                cur.execute("SELECT set_config('application_name', %s, false)", [APPLICATION_NAME])
                cur.execute("SELECT pg_backend_pid()")
                self.pid = cur.fetchone()[0]
            self.ready.set()
            self.value = self.fn()
        except BaseException as exc:  # surfaced to the test through outcome()
            self.error = exc
        finally:
            try:
                connections.close_all()
            finally:
                self.ready.set()
                self.done.set()

    def outcome(self, timeout=WAIT):
        """(value, error) of the finished worker."""
        if not self.done.wait(timeout):
            raise HarnessTimeout(f"worker {self.name} did not finish")
        self.retrieved = True
        return self.value, self.error

    def result(self):
        """The value; any worker exception is raised in the test."""
        value, error = self.outcome()
        if error is not None:
            raise error
        return value

    def failure(self):
        """The exception the worker is expected to have raised."""
        value, error = self.outcome()
        if error is None:
            raise AssertionError(f"worker {self.name} succeeded unexpectedly: {value!r}")
        return error


class Harness:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.workers = []
        self.gates = []
        self._hooks = {}

    # --- workers and gates ----------------------------------------------

    def gate(self, wait=WAIT):
        gate = Gate(wait)
        self.gates.append(gate)
        return gate

    def start(self, name, fn, lock_timeout=LOCK_TIMEOUT):
        worker = Worker(name, fn, lock_timeout)
        self.workers.append(worker)
        worker.start()
        if not worker.ready.wait(WAIT):
            raise HarnessTimeout(f"worker {name} did not connect")
        if worker.pid is None:
            worker.result()
        return worker

    def hook(self, module, func, worker_name, *, before=None, after=None):
        """Run callables around ``module.func`` for the named worker only."""
        key = (module, func)
        if key not in self._hooks:
            real = getattr(module, func)
            table = self._hooks[key] = {}

            def dispatch(*args, **kwargs):
                pre, post = table.get(threading.current_thread().name, (None, None))
                if pre:
                    pre()
                value = real(*args, **kwargs)
                if post:
                    post()
                return value

            self.monkeypatch.setattr(module, func, dispatch)
        self._hooks[key][worker_name] = (before, after)

    def start_paused(self, name, fn, module, func, *, when="after"):
        """Start a worker and wait until it is paused around ``module.func``."""
        gate = self.gate()
        self.hook(module, func, name, **{when: gate.pause})
        worker = self.start(name, fn)
        self.wait_reached(gate, worker)
        return worker, gate

    def wait_reached(self, gate, worker):
        deadline = time.monotonic() + WAIT
        while not gate.reached.wait(0.01):
            if worker.done.is_set():
                _, error = worker.outcome()
                raise HarnessError(f"worker {worker.name} ended before the gate: {error!r}")
            if time.monotonic() > deadline:
                raise HarnessTimeout(f"worker {worker.name} never reached the gate")

    # --- observation -----------------------------------------------------

    @staticmethod
    def blockers(worker):
        return sql("SELECT pg_blocking_pids(%s)", [worker.pid])[0][0]

    def blocked_or_done(self, worker, by):
        """'blocked' once ``worker`` waits for ``by``; 'done' if it finishes."""
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if by.pid in self.blockers(worker):
                return "blocked"
            if worker.done.is_set():
                return "done"
            time.sleep(0.01)  # pacing of the poll, not a correctness assumption
        raise HarnessTimeout(f"worker {worker.name} neither blocked nor finished")

    def wait_blocked(self, worker, by):
        state = self.blocked_or_done(worker, by)
        if state != "blocked":
            _, error = worker.outcome()
            raise AssertionError(f"{worker.name} finished instead of blocking: {error!r}")

    @staticmethod
    def waiting_query(worker):
        return sql("SELECT query FROM pg_stat_activity WHERE pid = %s", [worker.pid])[0][0]

    # --- cleanup ---------------------------------------------------------

    def live_backends(self):
        pids = [w.pid for w in self.workers if w.pid is not None]
        if not pids:
            return []
        return [
            r[0] for r in sql(
                "SELECT pid FROM pg_stat_activity "
                "WHERE pid = ANY(%s) AND application_name = %s",
                [pids, APPLICATION_NAME],
            )
        ]

    def close(self):
        for gate in self.gates:
            gate.open()
        for worker in self.workers:
            worker.done.wait(WAIT)
        stuck = [w for w in self.workers if not w.done.is_set()]
        for worker in stuck:
            sql("SELECT pg_terminate_backend(%s)", [worker.pid])  # our own only
            worker.done.wait(WAIT)
        deadline = time.monotonic() + WAIT
        while self.live_backends():
            if time.monotonic() > deadline:
                raise HarnessError(f"backends left behind: {self.live_backends()}")
            time.sleep(0.01)
        if stuck:
            raise HarnessTimeout(f"workers had to be terminated: {[w.name for w in stuck]}")
        unseen = [(w.name, w.error) for w in self.workers if w.error and not w.retrieved]
        if unseen:
            raise HarnessError(f"unexamined worker errors: {unseen!r}")


# --- invariants -----------------------------------------------------------------


def _fmt(value):
    if value is None:
        return ""
    return value[0] if not value[1] else f"{value[0]}:{value[1]}"


def _memberships():
    return {
        m["pk"]: m for m in CompanyMembership.objects.values(
            "pk", "company_id", "access_level", "status", "joined_at"
        )
    }


def _overrides():
    return {
        (o["membership_id"], o["permission__code"]): (o["effect"], o["value"])
        for o in MembershipPermission.objects.values(
            "membership_id", "permission__code", "effect", "value"
        )
    }


def _admin_companies(memberships):
    return {
        m["company_id"] for m in memberships.values()
        if m["status"] == "active" and m["access_level"] == "admin"
    }


def baseline():
    """
    The starting state. Fixtures create memberships and overrides without audit
    rows, so the audit log can only be replayed from here, never from empty.
    """
    memberships = _memberships()
    return {
        "memberships": memberships,
        "overrides": _overrides(),
        "log_ids": set(AccessChangeLog.objects.values_list("pk", flat=True)),
        "admin_companies": _admin_companies(memberships),
    }


def check_invariants(start, results):
    """
    ``results`` are the AccessResults of every successful service call since
    ``start``. A no-op result carries no entries; a failed call leaves none.
    """
    logs = list(
        AccessChangeLog.objects.exclude(pk__in=start["log_ids"])
        .select_related("permission", "target", "actor")
        .order_by("created_at")
    )
    expected = sorted(str(e.pk) for r in results for e in r.log_entries)
    assert sorted(str(log.pk) for log in logs) == expected, "audit rows != successful changes"
    assert all(bool(r.log_entries) == r.changed for r in results)

    # Replaying the log from the baseline must arrive at the current state.
    state = {}
    for pk, m in start["memberships"].items():
        state[pk, "access_level"] = m["access_level"]
        state[pk, "status"] = m["status"]
    for (pk, code), value in start["overrides"].items():
        state[pk, code] = _fmt(value)
    for log in logs:
        if log.kind in ("approved", "created"):  # records state, changes nothing
            continue
        key = (log.target_id, log.permission.code if log.permission else log.kind)
        assert state.get(key, "") == log.old_value, f"broken audit chain at {key}: {log.kind}"
        assert log.old_value != log.new_value
        state[key] = log.new_value

    memberships, overrides = _memberships(), _overrides()
    for pk, m in memberships.items():
        assert state[pk, "access_level"] == m["access_level"], "level differs from audit replay"
        assert state[pk, "status"] == m["status"], "status differs from audit replay"
    replayed = {
        k: v for k, v in state.items() if k[1] not in ("access_level", "status") and v
    }
    assert replayed == {k: _fmt(v) for k, v in overrides.items()}, "overrides differ from replay"

    for pk, m in start["memberships"].items():
        if m["joined_at"] is not None:
            assert memberships[pk]["joined_at"] == m["joined_at"], "joined_at was overwritten"
    assert start["admin_companies"] <= _admin_companies(memberships), "a company lost its Admin"

    # No cross-company rows, no duplicates.
    for o in MembershipPermission.objects.select_related("membership", "granted_by"):
        assert o.company_id == o.membership.company_id
        assert o.granted_by is None or o.granted_by.company_id == o.company_id
    for a in MembershipJobRole.objects.select_related("membership", "job_role"):
        assert a.company_id == a.membership.company_id == a.job_role.company_id
    for log in logs:
        assert log.company_id == log.target.company_id
        assert log.actor is None or log.actor.company_id == log.company_id
    keys = list(MembershipPermission.objects.values_list("membership_id", "permission_id"))
    assert len(keys) == len(set(keys))
