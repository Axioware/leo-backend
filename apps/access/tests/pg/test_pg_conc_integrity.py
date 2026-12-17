"""Stage 7.3: the database itself holds company isolation under concurrency."""

import pytest
from django.db import transaction

from apps.access import services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied
from apps.access.services import OverrideSpec, change_access_level, set_permission_override
from apps.accounts.models import Company, CompanyMembership, MembershipJobRole

from .concurrency import baseline, check_invariants, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def in_transaction(statement, params, pause=None):
    def run():
        with transaction.atomic():
            sql(statement, params)
            if pause:
                pause()

    return run


def ordered(harness, first, second):
    """Run ``first`` uncommitted, ``second`` must wait for it and then fail."""
    gate = harness.gate()
    a = harness.start("a", in_transaction(*first, pause=gate.pause))
    harness.wait_reached(gate, a)
    b = harness.start("b", in_transaction(*second))
    harness.wait_blocked(b, by=a)
    gate.open()
    a.result()
    return sqlstate(b.failure())


@pytest.mark.parametrize("move_first", [True, False], ids=["move_first", "assign_first"])
@pytest.mark.parametrize("moved", ["membership", "job_role"])
def test_moving_a_parent_to_another_company_vs_a_new_assignment(harness, roles, svc, moved, move_first):
    member, role = svc["user"], roles["a_ops"]
    table, parent = {
        "membership": ("accounts_companymembership", member),
        "job_role": ("accounts_jobrole", role),
    }[moved]
    move = (f"UPDATE {table} SET company_id = %s WHERE id = %s", [svc["c2"].pk, parent.pk])
    assign = (
        "INSERT INTO accounts_membershipjobrole "
        "(id, company_id, membership_id, job_role_id, created_at) "
        "VALUES (gen_random_uuid(), %s, %s, %s, now())",
        [svc["c1"].pk, member.pk, role.pk],
    )
    first, second = (move, assign) if move_first else (assign, move)
    assert ordered(harness, first, second) == "23503"
    # Whatever committed, no assignment spans two companies.
    for a in MembershipJobRole.objects.select_related("membership", "job_role"):
        assert a.company_id == a.membership.company_id == a.job_role.company_id


@pytest.mark.parametrize("delete_first", [True, False], ids=["delete_first", "insert_first"])
def test_override_insert_vs_raw_membership_delete(harness, svc, delete_first):
    target = svc["ro"]
    delete = ("DELETE FROM accounts_companymembership WHERE id = %s", [target.pk])
    insert = (
        "INSERT INTO access_membershippermission (id, company_id, membership_id, permission_id, "
        "effect, value, created_at, updated_at) "
        "VALUES (gen_random_uuid(), %s, %s, %s, 'deny', '', now(), now())",
        [target.company_id, target.pk, svc["catalog"]["leads.view"].pk],
    )
    first, second = (delete, insert) if delete_first else (insert, delete)
    assert ordered(harness, first, second) == "23503"
    exists = CompanyMembership.objects.filter(pk=target.pk).exists()
    assert exists is not delete_first
    assert target.permission_overrides.count() == (0 if delete_first else 1)


def test_parallel_writes_in_two_companies_stay_separate(harness, svc):
    start = baseline()
    workers = []
    for name, target in (("a", svc["user"]), ("b", svc["other"])):
        spec = OverrideSpec("leads.delete", "grant")
        workers.append(harness.start_paused(
            name,
            lambda t=target: set_permission_override(Actor.system(), t, spec),
            services, "_log",
        ))
    # Both are inside their transaction at the same time.
    for _, gate in workers:
        gate.open()
    check_invariants(start, [w.result() for w, _ in workers])


def test_a_foreign_actor_is_refused_and_leaves_no_lock(harness, svc):
    start = baseline()
    error = harness.start(
        "a", lambda: change_access_level(Actor.api(svc["other"]), svc["user"], "read_only")
    ).failure()
    assert isinstance(error, AccessDenied) and error.code == "cross_company"

    with transaction.atomic():
        Company.objects.select_for_update(nowait=True).get(pk=svc["c1"].pk)
        for key in ("user", "other"):
            CompanyMembership.objects.select_for_update(nowait=True).get(pk=svc[key].pk)
    check_invariants(start, [])
