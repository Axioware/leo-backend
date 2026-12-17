"""Stage 7.3: concurrent permission-override writes."""

import pytest
from django.db import transaction

from apps.access import resolver, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts.models import CompanyMembership

from .concurrency import baseline, check_invariants, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()


def grant(target, code, value=""):
    return lambda: set_permission_override(SYSTEM, target, OverrideSpec(code, "grant", value))


def deny(target, code):
    return lambda: set_permission_override(SYSTEM, target, OverrideSpec(code, "deny"))


def race(harness, first, second):
    a, gate = harness.start_paused("a", first, services, "_log")
    b = harness.start("b", second)
    harness.wait_blocked(b, by=a)
    gate.open()
    return a, b


def test_identical_grants_log_once(harness, svc):
    target = svc["user"]
    start = baseline()
    a, b = race(harness, grant(target, "leads.delete"), grant(target, "leads.delete"))
    first, second = a.result(), b.result()
    assert first.changed and not second.changed and second.log_entries == ()
    check_invariants(start, [first, second])


def test_grant_then_deny(harness, svc):
    target = svc["user"]
    start = baseline()
    a, b = race(harness, grant(target, "leads.delete"), deny(target, "leads.delete"))
    first, second = a.result(), b.result()
    assert [e.old_value for e in second.log_entries] == ["grant"]
    check_invariants(start, [first, second])


def test_replace_all_then_single_set(harness, svc):
    target = svc["user"]
    start = baseline()
    a, b = race(
        harness,
        lambda: set_permission_overrides(SYSTEM, target, [OverrideSpec("leads.delete", "grant")]),
        deny(target, "leads.create"),
    )
    results = [a.result(), b.result()]
    check_invariants(start, results)
    assert set(target.permission_overrides.values_list("permission__code", flat=True)) == {
        "leads.delete", "leads.create",
    }


def test_clear_then_set(harness, svc):
    target = svc["user"]
    set_permission_override(SYSTEM, target, OverrideSpec("leads.delete", "grant"))
    start = baseline()
    a, b = race(
        harness,
        lambda: clear_permission_override(SYSTEM, target, "leads.delete"),
        deny(target, "leads.delete"),
    )
    first, second = a.result(), b.result()
    assert [(e.old_value, e.new_value) for e in second.log_entries] == [("", "deny")]
    check_invariants(start, [first, second])


@pytest.mark.parametrize(
    "change, code",
    [
        (lambda t: change_access_level(SYSTEM, t, "read_only"), "read_only_clamp"),
        (lambda t: change_access_level(SYSTEM, t, "admin"), "admin_overrides_not_allowed"),
        (lambda t: set_membership_status(SYSTEM, t, "removed"), "target_removed"),
    ],
    ids=["to_read_only", "to_admin", "removal"],
)
def test_a_waiting_override_sees_the_new_membership_state(harness, svc, change, code):
    target = svc["user"]
    start = baseline()
    a, b = race(harness, lambda: change(target), grant(target, "dialer.use"))
    first = a.result()
    error = b.failure()
    assert isinstance(error, AccessValidationError) and error.code == code
    check_invariants(start, [first])


def test_readers_see_the_old_or_the_new_set_never_a_mix(harness, svc):
    target = svc["user"]
    codes = ("leads.view", "leads.create")

    def read():
        values = resolver.get_effective(CompanyMembership.objects.get(pk=target.pk))
        return [values.value(c) for c in codes]

    writer, gate = harness.start_paused(
        "a",
        lambda: set_permission_overrides(SYSTEM, target, [OverrideSpec(c, "deny") for c in codes]),
        services, "_log",  # after the FIRST audit row: the second code is not written yet
    )
    assert read() == [True, True]
    gate.open()
    writer.result()
    assert read() == [False, False]


def test_the_unique_constraint_stops_concurrent_raw_duplicates(harness, svc):
    target, permission = svc["user"], svc["catalog"]["leads.delete"]
    gate = harness.gate()

    def insert(pause):
        def run():
            with transaction.atomic():
                sql(
                    "INSERT INTO access_membershippermission (id, company_id, membership_id, "
                    "permission_id, effect, value, created_at, updated_at) "
                    "VALUES (gen_random_uuid(), %s, %s, %s, 'grant', '', now(), now())",
                    [target.company_id, target.pk, permission.pk],
                )
                if pause:
                    pause()

        return run

    a = harness.start("a", insert(gate.pause))
    harness.wait_reached(gate, a)
    b = harness.start("b", insert(None))
    harness.wait_blocked(b, by=a)
    gate.open()
    a.result()
    assert sqlstate(b.failure()) == "23505"
    assert target.permission_overrides.count() == 1
