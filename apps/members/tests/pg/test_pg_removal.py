"""
Stage 11.3, Phase 4: member removal (Phase 2 behaviour) on separate PostgreSQL connections.

``remove_member`` checks the target, takes the company row lock, then re-reads the target and
recomputes what it holds UNDER that lock, and refuses a suspended company read from the locked
row. These races show each of those happens under the lock, which SQLite cannot show:

  * two Admins remove the same member: one succeeds, the other gets ``member_not_found`` (only
    the re-check under the lock can say so: without it the second would "succeed" as a no-op);
  * two Admins remove each other: never both;
  * the caller is demoted, removed or disabled while the removal waits: refused;
  * the company is suspended while it waits: ``company_suspended``;
  * the target's account is disabled while it waits: still removed (D6);
  * what the target holds changes while it waits: ``stale_removal_plan``.

One transaction is stopped holding the company lock, uncommitted; PostgreSQL (pg_blocking_pids)
must report the removal blocked by it before it is let go. Deadlock retry is off (conftest).
"""

import pytest
from django.db import transaction

from apps.access.models import AccessChangeLog
from apps.access.services import OverrideSpec, change_access_level, set_membership_status, set_permission_override
from apps.access.tests.pg.concurrency import evidence
from apps.accounts.models import Company, JobRole, User
from apps.accounts.services import assign_job_role
from apps.members import removal
from apps.teams.services import add_member, create_team

from .support import SYSTEM, code, expected_version, fresh, other_first, removal_first, remove

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def status_entries(member):
    return AccessChangeLog.objects.filter(target_id=member.pk, kind="status").count()


def lock_company_then(s, change):
    """Hold the company row lock (as every company writer does) and make ``change`` under it."""

    def run():
        Company.objects.select_for_update(no_key=True).get(pk=s["c1"].pk)
        change()

    return run


# --- removals against removals ---------------------------------------------------------------------


def test_two_admins_removing_the_same_member_one_wins_the_other_finds_nobody(harness, svc):
    expected = expected_version(svc, "user")
    first, second = removal_first(
        harness, remove(svc, "user", expected=expected, who="admin"),
        remove(svc, "user", expected=expected, who="admin2"), pause=(removal, "holdings"),
    )
    assert first.result().membership_id == svc["user"].pk
    assert code(second.failure()) == "member_not_found"  # from the re-check under the lock
    assert fresh(svc["user"]).status == "removed" and status_entries(svc["user"]) == 1
    evidence("same member twice: one removal, one member_not_found, one audit entry")


def test_two_admins_removing_each_other_never_both_go(harness, svc):
    first, second = removal_first(
        harness, remove(svc, "admin2", expected=expected_version(svc, "admin2"), who="admin"),
        remove(svc, "admin", expected=expected_version(svc, "admin"), who="admin2"), pause=(removal, "holdings"),
    )
    first.result()
    assert code(second.failure()) == "actor_inactive"
    assert fresh(svc["admin"]).status == "active" and fresh(svc["admin2"]).status == "removed"
    assert status_entries(svc["admin"]) == 0
    evidence("mutual removal: the second Admin was already removed, actor_inactive")


# --- the caller changes while the removal waits -----------------------------------------------------


@pytest.mark.parametrize(
    "change, expected_code",
    [
        ("demoted", "not_authorized"),
        ("removed", "actor_inactive"),
        ("disabled", "actor_inactive"),
    ],
)
def test_a_caller_changed_while_the_removal_waits_is_refused(harness, svc, change, expected_code):
    expected = expected_version(svc, "user")
    holder_call = {
        "demoted": lambda: change_access_level(SYSTEM, svc["admin"], "user"),
        "removed": lambda: set_membership_status(SYSTEM, svc["admin"], "removed"),
        "disabled": lock_company_then(
            svc, lambda: User.objects.filter(pk=svc["admin"].user_id).update(is_active=False)
        ),
    }[change]
    holder, waiter = other_first(harness, holder_call, remove(svc, "user", expected=expected))
    holder.result()
    assert code(waiter.failure()) == expected_code
    assert fresh(svc["user"]).status == "active" and status_entries(svc["user"]) == 0
    evidence(f"caller {change} while waiting: {expected_code}")


# --- the company, or the target's account, changes while the removal waits --------------------------


def test_a_company_suspended_while_the_removal_waits_is_refused(harness, svc):
    """The suspension is read from the row the removal locked, as it stands once the lock is granted."""
    expected = expected_version(svc, "user")

    def suspend():
        with transaction.atomic():
            Company.objects.filter(pk=svc["c1"].pk).update(status=Company.Status.SUSPENDED)

    holder, waiter = other_first(harness, suspend, remove(svc, "user", expected=expected))
    holder.result()
    assert code(waiter.failure()) == "company_suspended"
    assert fresh(svc["user"]).status == "active" and status_entries(svc["user"]) == 0
    evidence("suspended while waiting: company_suspended")


def test_a_target_account_disabled_while_the_removal_waits_is_still_removed(harness, svc):
    """D6: the account's state is not part of the plan, and removal is how it is cleaned up."""
    expected = expected_version(svc, "user")
    holder, waiter = other_first(
        harness,
        lock_company_then(svc, lambda: User.objects.filter(pk=svc["user"].user_id).update(is_active=False)),
        remove(svc, "user", expected=expected),
    )
    holder.result()
    assert waiter.result().membership_id == svc["user"].pk
    assert fresh(svc["user"]).status == "removed" and status_entries(svc["user"]) == 1
    evidence("target disabled while waiting: removed")


# --- what the target holds changes while the removal waits ---------------------------------------


@pytest.mark.parametrize("change", ["access_level", "team", "job_role", "override"])
def test_a_holding_changed_while_the_removal_waits_makes_the_plan_stale(harness, svc, change):
    team = create_team(SYSTEM, svc["c1"], "Alpha", [svc["ro"]])
    role = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    expected = expected_version(svc, "user")
    holder_call = {
        "access_level": lambda: change_access_level(SYSTEM, svc["user"], "read_only"),
        "team": lambda: add_member(SYSTEM, team, svc["user"]),
        "job_role": lambda: assign_job_role(svc["user"], role),
        "override": lambda: set_permission_override(SYSTEM, svc["user"], OverrideSpec("leads.scope", "grant", "all")),
    }[change]
    holder, waiter = other_first(harness, holder_call, remove(svc, "user", expected=expected))
    holder.result()
    assert code(waiter.failure()) == "stale_removal_plan"  # recomputed under the lock
    assert fresh(svc["user"]).status == "active" and status_entries(svc["user"]) == 0
    evidence(f"{change} changed while waiting: stale_removal_plan")
