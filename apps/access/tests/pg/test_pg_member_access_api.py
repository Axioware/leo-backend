"""
Stage 11.2 on PostgreSQL: the member-access API wrappers under real overlap.

    change_member_access_level        set_member_permission_override
    clear_member_permission_override

Each wrapper checks that the target is listed (an ACTIVE membership of an ACTIVE account of the
company) BEFORE any lock, takes the company row lock (FOR NO KEY UPDATE), then checks AGAIN under
it, and only then calls the access service, whose ``_open`` re-reads target and actor.

Every race here:
  1. stops a competing transaction ("a") while it holds the company row lock, its change still
     uncommitted (a gate, never a sleep);
  2. starts the wrapper ("b") on its own connection. Its first check still sees the target listed,
     because "a" has not committed, so it goes on to the company lock;
  3. waits until PostgreSQL (pg_blocking_pids) reports "b" blocked by "a" on accounts_company,
     with the access service NOT yet entered: "b" waits on the wrapper's own lock;
  4. lets "a" commit, then checks the outcome, and that the refused call wrote nothing.

The exact refusal code tells which check refused. ``member_not_found`` comes only from the
wrapper's re-check under the lock. Without that re-check:
  * a removed target reaches the service and gets ``target_removed``;
  * a disabled account passes, because the service does not check the target's account, and the
    change would be made.

Deadlock retry is off (conftest), so nothing hides a lock-order fault.
"""

import pytest
from django.db import transaction

from apps.access import services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_member_access_level,
    clear_member_permission_override,
    set_member_permission_override,
    set_membership_status,
)
from apps.accounts.models import Company, CompanyMembership, User

from .concurrency import baseline, check_invariants

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
CODE = "ai.bot"  # a boolean permission an Admin may grant to a User

# wrapper name -> (the access service it calls, a factory of the call)
OPERATIONS = {
    "level": (
        "change_access_level",
        lambda s, actor, target: change_member_access_level(
            Actor.api(s[actor]), s["c1"].pk, s[target].pk, "read_only"
        ),
    ),
    "grant": (
        "set_permission_override",
        lambda s, actor, target: set_member_permission_override(
            Actor.api(s[actor]), s["c1"].pk, s[target].pk, OverrideSpec(CODE, "grant")
        ),
    ),
    "clear": (
        "clear_permission_override",
        lambda s, actor, target: clear_member_permission_override(
            Actor.api(s[actor]), s["c1"].pk, s[target].pk, CODE
        ),
    ),
}


@pytest.fixture
def acc(svc):
    """svc, plus a stored deny of CODE on "user" and on "ro", so every clear has something to clear.

    The rows are created directly, without audit entries, as the svc fixture does; ``baseline()``
    is taken after them.
    """
    for who in ("user", "ro"):
        MembershipPermission.objects.create(
            membership=svc[who], permission=svc["catalog"][CODE], effect="deny"
        )
    return svc


def wrapper_call(s, operation, *, actor="admin", target="user"):
    return lambda: OPERATIONS[operation][1](s, actor, target)


def watch_service(harness, operation, worker_name="b"):
    """Record whether ``worker_name`` entered the access service behind ``operation``."""
    entered = []
    harness.hook(services, OPERATIONS[operation][0], worker_name, before=lambda: entered.append(True))
    return entered


# --- the competing transactions ------------------------------------------------------------------


def remove_member(s, who):
    """The real status service: locks company, target, actor; paused just before its audit entry."""
    return lambda: set_membership_status(SYSTEM, s[who], "removed")


def hold_company_lock_and_disable_account(s, who, gate):
    """
    A transaction that holds the company row lock (as every access change does) and disables the
    member's account before committing. The account's own save path takes no company lock, so a
    holder that also deactivates is the only way to make the deactivation land exactly while the
    wrapper waits.
    """

    def run():
        with transaction.atomic():
            Company.objects.select_for_update(no_key=True).get(pk=s["c1"].pk)
            user = User.objects.get(pk=s[who].user_id)
            user.is_active = False
            user.save(update_fields=["is_active"])
            gate.pause()

    return run


def start_removal(harness, s, who):
    a, gate = harness.start_paused("a", remove_member(s, who), services, "_log", when="before")
    return a, gate


def start_disable(harness, s, who):
    gate = harness.gate()
    a = harness.start("a", hold_company_lock_and_disable_account(s, who, gate))
    harness.wait_reached(gate, a)
    return a, gate


def wrapper_waits_on_company(harness, b, a, entered):
    """``b`` is blocked by ``a`` on the company row, and has not reached the access service."""
    harness.wait_blocked(b, by=a)
    query = harness.waiting_query(b)
    assert '"accounts_company"' in query and "FOR NO KEY UPDATE" in query
    assert entered == [], "the wrapper must wait on its own company lock, before the service"


# --- state snapshots -----------------------------------------------------------------------------


def snapshot(member):
    m = CompanyMembership.objects.get(pk=member.pk)
    overrides = set(
        MembershipPermission.objects.filter(membership=member).values_list("permission__code", "effect", "value")
    )
    return m.access_level, overrides


def logs_for(member):
    return list(AccessChangeLog.objects.filter(target=member).values_list("kind", flat=True))


# --- 1-3: the target is removed while the wrapper waits for the company lock ---------------------


@pytest.mark.parametrize("operation", ["level", "grant", "clear"])
def test_target_removed_while_the_wrapper_waits_is_refused_under_the_lock(harness, acc, operation):
    target = acc["user"]
    before = snapshot(target)
    start = baseline()

    a, gate = start_removal(harness, acc, "user")
    entered = watch_service(harness, operation)
    b = harness.start("b", wrapper_call(acc, operation))
    wrapper_waits_on_company(harness, b, a, entered)
    gate.open()

    removal = a.result()
    error = b.failure()
    assert isinstance(error, AccessValidationError) and error.code == "member_not_found"
    assert entered == [], "refused by the wrapper's re-check, not by the service"
    assert CompanyMembership.objects.get(pk=target.pk).status == "removed"
    # Nothing but the removal: level and overrides unchanged, one audit entry (the status).
    assert snapshot(target) == before
    assert logs_for(target) == ["status"]
    check_invariants(start, [removal])


# --- the target's account is disabled while the wrapper waits ------------------------------------


@pytest.mark.parametrize("operation", ["level", "grant", "clear"])
def test_account_disabled_while_the_wrapper_waits_is_refused_under_the_lock(harness, acc, operation):
    target = acc["user"]
    before = snapshot(target)
    start = baseline()

    a, gate = start_disable(harness, acc, "user")
    entered = watch_service(harness, operation)
    b = harness.start("b", wrapper_call(acc, operation))
    wrapper_waits_on_company(harness, b, a, entered)
    gate.open()

    a.result()
    error = b.failure()
    assert isinstance(error, AccessValidationError) and error.code == "member_not_found"
    assert entered == [], "refused by the wrapper's re-check, not by the service"
    assert User.objects.get(pk=target.user_id).is_active is False
    # The membership itself is untouched and nothing was written for it.
    assert CompanyMembership.objects.get(pk=target.pk).status == "active"
    assert snapshot(target) == before
    assert logs_for(target) == []
    check_invariants(start, [])


# --- the actor is removed while the wrapper waits ------------------------------------------------


@pytest.mark.parametrize("operation", ["level", "grant", "clear"])
def test_actor_removed_while_the_wrapper_waits_is_refused_by_the_service(harness, acc, operation):
    """
    The wrapper only checks the target. The actor is re-read by the service under the same lock,
    so the waiting call is refused there (``actor_inactive``), after the wrapper let it through.
    """
    target = acc["user"]
    before = snapshot(target)
    start = baseline()

    a, gate = start_removal(harness, acc, "admin2")
    entered = watch_service(harness, operation)
    b = harness.start("b", wrapper_call(acc, operation, actor="admin2"))
    wrapper_waits_on_company(harness, b, a, entered)
    gate.open()

    removal = a.result()
    error = b.failure()
    assert isinstance(error, AccessDenied) and error.code == "actor_inactive"
    assert entered == [True], "the target was still listed: the service ran and refused"
    assert snapshot(target) == before
    assert logs_for(target) == []
    check_invariants(start, [removal])


# --- control: the same wait, with nothing that should stop it ------------------------------------


@pytest.mark.parametrize("operation", ["level", "grant", "clear"])
def test_a_waiting_wrapper_goes_ahead_when_another_member_is_removed(harness, acc, operation):
    """
    Same overlap, but "a" removes a different member. After waiting, the wrapper must make its
    change, so the refusals above come from the target's new state, not from the wait itself.
    """
    target = acc["user"]
    start = baseline()

    a, gate = start_removal(harness, acc, "ro")
    entered = watch_service(harness, operation)
    b = harness.start("b", wrapper_call(acc, operation))
    wrapper_waits_on_company(harness, b, a, entered)
    gate.open()

    removal = a.result()
    fresh, result = b.result()
    assert entered == [True]
    assert result.changed is True and len(result.log_entries) == 1
    level, overrides = snapshot(target)
    expected = {
        "level": ("read_only", {(CODE, "deny", "")}),
        "grant": ("user", {(CODE, "grant", "")}),
        "clear": ("user", set()),
    }[operation]
    assert (level, overrides) == expected
    assert fresh.pk == target.pk and fresh.access_level == level
    check_invariants(start, [removal, result])
