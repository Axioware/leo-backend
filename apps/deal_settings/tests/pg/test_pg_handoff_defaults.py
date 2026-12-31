"""
Stage D2.2c-3 H5 on PostgreSQL: the hand-off defaults' integrity and locking.

* migration 0004's composite keys: ``(company_id, dispo_id)`` / ``(company_id, tc_id)`` ->
  ``accounts_companymembership(company_id, id)``, immediate, MATCH SIMPLE (NULL skips), validated;
* a raw row naming another company's member is refused by PostgreSQL itself; one row per company;
* the defaults writer takes the company row first, so it serialises with member removal and with
  job-role removal, in both orders, without deadlock:
    - removal first: the write waits on the company row, then re-reads the member (removed):
      ``seat_holder_not_found``;
    - write first: the removal waits on the company row and finds the new default in its holdings,
      so a plan previewed before it is stale (``stale_removal_plan``), nothing removed;
    - job role taken away first: the write waits, then ``seat_holder_ineligible``;
    - write first: the job-role removal waits, then completes (the stored default becomes
      ineligible and is ignored by the form).
"""

import uuid

import pytest
from django.db import IntegrityError, connection, transaction

from apps.access.actors import Actor
from apps.access.resolver import get_effective
from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.access.tests.pg.concurrency import WAIT, Harness, evidence
from apps.access.tests.pg.pg_schema import rows
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role, ensure_default_job_roles, unassign_member_job_role
from apps.common import retry
from apps.deal_settings import handoff
from apps.deal_settings.models import HandoffDefaults
from apps.members import removal
from apps.members.tests.pg.support import hold

pytestmark = [pytest.mark.pg]

FOREIGN_KEY, UNIQUE = "23503", "23505"
COMPANY_ROW = 'SELECT "accounts_company"'


def refused(sqlstate, constraint, call):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        call()
    cause = caught.value.__cause__
    assert cause.sqlstate == sqlstate, cause
    if constraint:
        assert cause.diag.constraint_name == constraint, cause
    return cause


def give(member, *slugs):
    for slug in slugs:
        assign_job_role(member, JobRole.objects.get(company=member.company, slug=slug))
    return member


def _setup(s):
    for key in ("c1", "c2"):
        ensure_default_job_roles(s[key])
    m = s["member"]
    s["dispo"] = give(m(s["c1"], "dispo@example.com", "user"), "operations")
    s["coord"] = give(m(s["c1"], "coord@example.com", "user"), "tc")
    s["foreign"] = give(m(s["c2"], "foreign@example.com", "user"), "operations", "tc")
    s["admin2"] = m(s["c1"], "admin2@example.com", "admin")
    return s


@pytest.fixture
def hd(world):
    return _setup(world)


# --- structure ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name, column", [("deal_settings_handoffdefaults_company_dispo_fk", "dispo_id"),
                                          ("deal_settings_handoffdefaults_company_tc_fk", "tc_id")])
def test_each_default_has_an_immediate_validated_company_scoped_key(db, name, column):
    found = rows(
        """
        SELECT r.relname, k.confmatchtype::text, k.condeferrable, k.convalidated,
          ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.n ORDER BY x.i),
          ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY x(n, i)
                JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.n ORDER BY x.i)
        FROM pg_constraint k JOIN pg_class r ON r.oid = k.confrelid
        WHERE k.conname = %s AND k.contype = 'f'
        """,
        [name],
    )
    assert found == [("accounts_companymembership", "s", False, True, ["company_id", column], ["company_id", "id"])]


def test_the_company_is_unique(db):
    found = rows(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
        ["deal_settings_handoffdefaults_company_unique"],
    )
    assert found == [("UNIQUE (company_id)",)]


# --- rows ---------------------------------------------------------------------------------------


def _raw_insert(company_id, dispo_id=None, tc_id=None):
    def run():
        with connection.cursor() as cur:
            cur.execute(
                'INSERT INTO "deal_settings_handoffdefaults" (id, created_at, updated_at, company_id, dispo_id, tc_id) '
                "VALUES (%s, now(), now(), %s, %s, %s)",
                [uuid.uuid4(), company_id, dispo_id, tc_id],
            )
    return run


@pytest.mark.parametrize("column", ["dispo", "tc"])
def test_postgresql_refuses_another_companys_member(hd, column):
    s = hd
    constraint = f"deal_settings_handoffdefaults_company_{column}_fk"
    refused(FOREIGN_KEY, constraint, _raw_insert(s["c1"].pk, **{f"{column}_id": s["foreign"].pk}))
    assert not HandoffDefaults.objects.exists()


def test_null_defaults_and_a_second_row_per_company(hd):
    s = hd
    _raw_insert(s["c1"].pk)()  # both NULL: MATCH SIMPLE skips the keys
    refused(UNIQUE, "deal_settings_handoffdefaults_company_unique", _raw_insert(s["c1"].pk, s["dispo"].pk))
    assert HandoffDefaults.objects.filter(company=s["c1"]).count() == 1


# --- concurrency --------------------------------------------------------------------------------


@pytest.fixture
def harness(transactional_db, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.fixture
def chd(harness, world):
    return _setup(world)


def settled(harness):
    for worker in harness.workers:
        assert worker.done.wait(WAIT), f"{worker.name} still running"


def race(harness, holder_call, waiter_call, waiting_on):
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    harness.wait_blocked(waiter, holder)
    query = harness.waiting_query(waiter)
    assert query.startswith(waiting_on), query
    gate.open()
    return holder, waiter


def write(s, **changes):
    admin = s["admin"]
    return lambda: handoff.update_defaults(
        Actor.api(admin), admin.company_id, get_effective(CompanyMembership.objects.get(pk=admin.pk)), changes,
    )


def remove(s, who, version):
    return lambda: removal.remove_member(Actor.api(s["admin2"]), s["c1"].pk, s[who].pk, expected_version=version)


def plan(s, who):
    target = removal.removable_member(s["c1"].pk, s[who].pk)
    return removal.removal_version(target, removal.holdings(target))


def test_a_removal_first_refuses_the_default(chd, harness):
    s = chd
    holder, waiter = race(harness, remove(s, "dispo", plan(s, "dispo")), write(s, dispo=s["dispo"].pk), COMPANY_ROW)
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert isinstance(error, handoff.HandoffDefaultsInvalid) and error.fields == {"dispo": [{"code": "seat_holder_not_found"}]}
    assert not HandoffDefaults.objects.exists()
    evidence("removal first: the defaults write waited on the company row, then seat_holder_not_found")


def test_a_default_set_first_makes_an_earlier_removal_plan_stale(chd, harness):
    s = chd
    earlier = plan(s, "dispo")
    holder, waiter = race(harness, write(s, dispo=s["dispo"].pk), remove(s, "dispo", earlier), COMPANY_ROW)
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert getattr(error, "code", None) == "stale_removal_plan"
    assert HandoffDefaults.objects.get(company=s["c1"]).dispo_id == s["dispo"].pk
    assert CompanyMembership.objects.get(pk=s["dispo"].pk).status == "active"
    evidence("default first: the removal waited on the company row, saw the default: stale_removal_plan")


def test_a_removal_with_a_current_plan_clears_the_default(chd, harness):
    s = chd
    write(s, dispo=s["dispo"].pk, tc=s["coord"].pk)()
    result = remove(s, "dispo", plan(s, "dispo"))()
    assert result.handoff_defaults_cleared == ("dispo",)
    row = HandoffDefaults.objects.get(company=s["c1"])
    assert (row.dispo_id, row.tc_id) == (None, s["coord"].pk)


def _take_role(s, who, slug):
    role = JobRole.objects.get(company=s["c1"], slug=slug)
    return lambda: unassign_member_job_role(Actor.api(s["admin2"]), s["c1"].pk, s[who].pk, role.pk)


def test_a_job_role_removed_first_refuses_the_default(chd, harness):
    s = chd
    holder, waiter = race(harness, _take_role(s, "coord", "tc"), write(s, tc=s["coord"].pk), COMPANY_ROW)
    holder.result()
    error = waiter.failure()
    settled(harness)
    assert error.fields == {"tc": [{"code": "seat_holder_ineligible"}]}
    assert not HandoffDefaults.objects.exists()


def test_a_default_set_first_finishes_before_the_job_role_removal(chd, harness):
    s = chd
    holder, waiter = race(harness, write(s, tc=s["coord"].pk), _take_role(s, "coord", "tc"), COMPANY_ROW)
    holder.result()
    waiter.result()
    settled(harness)
    assert HandoffDefaults.objects.get(company=s["c1"]).tc_id == s["coord"].pk  # stored, now ineligible
    assert handoff.settings_of(s["c1"].pk)["tc"]["eligible"] is False


def test_two_default_writes_serialise_on_the_company_row(chd, harness):
    s = chd
    holder, waiter = race(harness, write(s, dispo=s["dispo"].pk), write(s, tc=s["coord"].pk), COMPANY_ROW)
    holder.result()
    waiter.result()
    settled(harness)
    row = HandoffDefaults.objects.get(company=s["c1"])
    assert (row.dispo_id, row.tc_id) == (s["dispo"].pk, s["coord"].pk)  # one row, both writes kept
