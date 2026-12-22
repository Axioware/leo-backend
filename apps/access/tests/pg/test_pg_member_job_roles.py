"""
Stage 11.1 on PostgreSQL: giving and taking job roles through the actor-aware services, under
real overlap. Every race stops the first call while it holds its locks and waits until
PostgreSQL (pg_blocking_pids) reports the second call blocked by it. Deadlock retry is off
(conftest), so nothing hides a lock-order fault.

Lock order of a job-role change: company row, target membership, acting membership (the access
services' ``_open``), then the job role row.
"""

import pytest
from django.db import transaction

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_membership_status,
)
from apps.accounts import services as account_services
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole, MembershipJobRoleChangeLog
from apps.accounts.services import assign_job_role, assign_member_job_role, unassign_member_job_role
from apps.invitations import services as invitation_services
from apps.invitations.tests.helpers import emailed
from apps.teams import services as team_services

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
Log = MembershipJobRoleChangeLog


@pytest.fixture
def jr(svc):
    svc["sales"] = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    svc["ops"] = JobRole.objects.create(company=svc["c1"], name="Operations", slug="operations")
    return svc


def give(s, who, target="user", role="sales"):
    return lambda: assign_member_job_role(Actor.api(s[who]), s["c1"].pk, s[target].pk, s[role].pk)


def take(s, who, target="user", role="sales"):
    return lambda: unassign_member_job_role(Actor.api(s[who]), s["c1"].pk, s[target].pk, s[role].pk)


def paused_in_job_role_change(harness, name, fn, *, at="open_member_change"):
    """Start ``fn`` and hold it right after ``at`` (company, target, actor locked; or the role too)."""
    module = access_services if at == "open_member_change" else account_services
    when = "after" if at == "open_member_change" else "before"
    return harness.start_paused(name, fn, module, at, when=when)


def blocked_on_company(harness, waiter, holder):
    harness.wait_blocked(waiter, by=holder)
    assert '"accounts_company"' in harness.waiting_query(waiter)


def held(member):
    return set(MembershipJobRole.objects.filter(membership=member).values_list("job_role__slug", flat=True))


# --- two job-role changes ------------------------------------------------------------------------


def test_two_managers_give_the_same_role_at_once(harness, jr):
    a, gate = paused_in_job_role_change(harness, "a", give(jr, "admin"))
    b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    assert a.result()[1] is True and b.result()[1] is False
    assert held(jr["user"]) == {"sales"} and Log.objects.count() == 1


def test_a_removal_and_a_new_assignment_of_the_same_role(harness, jr):
    assign_job_role(jr["user"], jr["sales"])
    a, gate = paused_in_job_role_change(harness, "a", take(jr, "admin"))
    b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    assert b.result()[1] is True  # it saw the removal and gave the role again
    assert held(jr["user"]) == {"sales"}
    assert list(Log.objects.order_by("created_at").values_list("kind", flat=True)) == ["unassigned", "assigned"]


def test_two_removals_of_the_same_role(harness, jr):
    assign_job_role(jr["user"], jr["sales"])
    a, gate = paused_in_job_role_change(harness, "a", take(jr, "admin"))
    b = harness.start("b", take(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    assert b.failure().code == "job_role_not_assigned"
    assert held(jr["user"]) == set() and Log.objects.count() == 1


# --- against access changes ----------------------------------------------------------------------


def test_a_promotion_committing_first_stops_the_managers_change(harness, jr):
    a, gate = harness.start_paused("a", lambda: change_access_level(Actor.api(jr["admin"]), jr["user"], "admin"),
                                   access_services, "_authorize", when="after")
    b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    error = b.failure()
    assert isinstance(error, AccessDenied) and error.code == "only_admin_manages_admin"
    assert held(jr["user"]) == set() and Log.objects.count() == 0


def test_a_managers_change_committing_first_is_kept_after_a_promotion(harness, jr):
    a, gate = paused_in_job_role_change(harness, "a", give(jr, "manager"))
    b = harness.start("b", lambda: change_access_level(Actor.api(jr["admin"]), jr["user"], "admin"))
    blocked_on_company(harness, b, a)
    gate.open()
    assert a.result()[1] is True and b.result().changed
    assert held(jr["user"]) == {"sales"}
    assert CompanyMembership.objects.get(pk=jr["user"].pk).access_level == "admin"


def test_losing_manage_access_first_stops_the_change(harness, jr):
    a, gate = harness.start_paused(
        "a", lambda: clear_permission_override(SYSTEM, jr["manager"], "team.manage_access"),
        access_services, "_lock_permissions", when="after",
    )
    b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    assert b.failure().code == "not_authorized" and held(jr["user"]) == set()


def test_a_removal_from_the_company_first_makes_the_target_not_found(harness, jr):
    a, gate = harness.start_paused("a", lambda: set_membership_status(Actor.api(jr["admin"]), jr["user"], "removed"),
                                   access_services, "_authorize", when="after")
    b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    assert b.failure().code == "member_not_found"
    assert held(jr["user"]) == set() and Log.objects.count() == 0


def test_a_change_first_then_a_removal_keeps_the_role_as_history(harness, jr):
    a, gate = paused_in_job_role_change(harness, "a", give(jr, "manager"))
    b = harness.start("b", lambda: set_membership_status(Actor.api(jr["admin"]), jr["user"], "removed"))
    blocked_on_company(harness, b, a)
    gate.open()
    assert a.result()[1] is True and b.result().changed
    assert held(jr["user"]) == {"sales"}  # removal keeps job-role assignments


# --- against a Django-admin deactivation of the role (no company lock) --------------------------


def test_an_assignment_holding_the_role_row_makes_a_deactivation_wait(harness, jr):
    a, gate = paused_in_job_role_change(harness, "a", give(jr, "manager"), at="_log_job_role_change")

    def deactivate():
        role = JobRole.objects.get(pk=jr["sales"].pk)
        role.is_active = False
        role.save()

    b = harness.start("b", deactivate)
    harness.wait_blocked(b, by=a)
    assert '"accounts_jobrole"' in harness.waiting_query(b)
    gate.open()
    assert a.result()[1] is True
    b.result()
    assert held(jr["user"]) == {"sales"}  # deactivation keeps existing assignments
    assert not JobRole.objects.get(pk=jr["sales"].pk).is_active


def test_a_deactivation_committing_first_refuses_the_assignment(harness, jr):
    gate = harness.gate()

    def deactivate_and_hold():
        with transaction.atomic():
            JobRole.objects.filter(pk=jr["sales"].pk).update(is_active=False)
            gate.pause()

    a = harness.start("a", deactivate_and_hold)
    harness.wait_reached(gate, a)
    b = harness.start("b", give(jr, "manager"))
    harness.wait_blocked(b, by=a)
    assert '"accounts_jobrole"' in harness.waiting_query(b)
    gate.open()
    a.result()
    assert b.failure().code == "job_role_inactive" and held(jr["user"]) == set()


# --- against other company-locked work: no deadlock ---------------------------------------------


@pytest.mark.parametrize("first", ["job_role", "teams"])
def test_job_roles_and_teams_serialise_without_deadlock(harness, jr, first):
    team = lambda: team_services.create_team(Actor.api(jr["admin"]), jr["c1"], "Pod", [jr["ro"]])
    if first == "job_role":
        a, gate = paused_in_job_role_change(harness, "a", give(jr, "manager"))
        b = harness.start("b", team)
    else:
        a, gate = harness.start_paused("a", team, team_services, "_open", when="after")
        b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    b.result()
    assert held(jr["user"]) == {"sales"}


@pytest.mark.parametrize("first", ["job_role", "acceptance"])
def test_job_roles_and_invitation_acceptance_serialise_without_deadlock(harness, jr, first):
    result = invitation_services.create_invitation(Actor.api(jr["admin"]), jr["c1"].pk, "newbie@example.com")
    token = emailed(result)
    accept = lambda: invitation_services.accept_invitation(
        token, password="Sufficiently-long-9x", first_name="New").pk
    if first == "job_role":
        a, gate = paused_in_job_role_change(harness, "a", give(jr, "manager"))
        b = harness.start("b", accept)
    else:
        a, gate = harness.start_paused("a", accept, invitation_services, "set_membership_status", when="before")
        b = harness.start("b", give(jr, "manager"))
    blocked_on_company(harness, b, a)
    gate.open()
    a.result()
    b.result()
    assert held(jr["user"]) == {"sales"}
    assert CompanyMembership.objects.filter(user__email="newbie@example.com", status="active").count() == 1


# --- the lock order itself -----------------------------------------------------------------------


def test_the_statements_lock_company_target_actor_then_role(jr):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        give(jr, "manager")()
    locks = [q["sql"] for q in ctx.captured_queries if "FOR " in q["sql"]]
    assert '"accounts_company"' in locks[0] and "FOR NO KEY UPDATE" in locks[0]
    assert '"accounts_companymembership"' in locks[1] and str(jr["user"].pk).replace("-", "") in locks[1].replace("-", "")
    assert '"accounts_companymembership"' in locks[2] and str(jr["manager"].pk).replace("-", "") in locks[2].replace("-", "")
    assert '"accounts_jobrole"' in locks[-1]


def test_the_database_keeps_the_log_append_only(jr):
    from django.db import IntegrityError, connection

    give(jr, "admin")()
    for statement in ('UPDATE "accounts_membershipjobrolechangelog" SET kind = \'unassigned\'',
                      'DELETE FROM "accounts_membershipjobrolechangelog"'):
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cur:
            cur.execute(statement)
    assert Log.objects.get().kind == "assigned"


def test_the_database_keeps_the_log_in_one_company(jr):
    """The composite foreign keys refuse a row whose target, actor or role is of another company."""
    from django.db import IntegrityError, connection

    give(jr, "admin")()
    entry = Log.objects.get()
    foreign_role = JobRole.objects.create(company=jr["c2"], name="X", slug="x")
    for column, value in (("target_id", jr["other"].pk), ("actor_id", jr["other"].pk), ("job_role_id", foreign_role.pk)):
        values = {"target_id": entry.target_id, "actor_id": entry.actor_id, "job_role_id": entry.job_role_id, column: value}
        with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cur:
            cur.execute(
                'INSERT INTO "accounts_membershipjobrolechangelog" '
                "(id, company_id, target_id, actor_id, job_role_id, kind, source, created_at) "
                "VALUES (gen_random_uuid(), %s, %s, %s, %s, 'assigned', 'api', now())",
                [jr["c1"].pk, values["target_id"], values["actor_id"], values["job_role_id"]],
            )
