"""
GET /api/v1/companies/{company_id}/members/ on PostgreSQL (Stage 10, step 7). It only reads, so it
never waits for an access change that holds the company and membership locks: it answers at once,
with the committed state (the change is held at ``access_services._log``, inside its locks, while the
list is read on another connection), and the next request shows the change. That includes a change
to the caller's own team.manage_access, which decides which fields they see.
"""

import pytest
from django.urls import reverse

from apps.access import resolver
from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.services import OverrideSpec
from apps.accounts.models import CompanyMembership

from ..drf_support import jwt_client
from .concurrency import evidence

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
BASIC = {"id", "first_name", "last_name", "full_name", "job_roles"}
ACCESS = BASIC | {"email", "access_level", "joined_at", "last_login", "permissions"}


def read(caller):
    url = reverse("member-list", kwargs={"company_id": caller.company_id})
    return lambda: jwt_client(caller.user).get(url).json()["results"]


def row(results, membership):
    return next(r for r in results if r["id"] == str(membership.pk))


def enforced(membership):
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=membership.pk)).values)


def held(harness, change):
    return harness.start_paused("first", change, access_services, "_log", when="before")


def test_the_list_does_not_wait_for_an_access_level_change(harness, svc):
    admin, user = svc["admin"], svc["user"]
    holder, gate = held(harness, lambda: access_services.change_access_level(SYSTEM, user, "read_only"))
    seen = harness.start("reader", read(admin)).result()  # done while the change holds its locks
    assert not gate.release.is_set()
    assert row(seen, user)["access_level"] == "user" and row(seen, user)["permissions"]["leads.create"] is True
    gate.open()
    holder.result()
    after = row(read(admin)(), user)
    assert after["access_level"] == "read_only" and after["permissions"] == enforced(user)
    evidence("members list during a level change: answered at once, committed state, then the new one")


def test_the_list_does_not_wait_for_a_permission_change(harness, svc):
    admin, user = svc["admin"], svc["user"]
    holder, gate = held(
        harness, lambda: access_services.set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant")))
    seen = harness.start("reader", read(admin)).result()
    assert not gate.release.is_set() and row(seen, user)["permissions"]["leads.delete"] is False
    gate.open()
    holder.result()
    after = row(read(admin)(), user)
    assert after["permissions"]["leads.delete"] is True and after["permissions"] == enforced(user)
    evidence("members list during a permission change: answered at once, then the new value")


def test_a_revocation_of_the_callers_manage_access_applies_on_the_next_request(harness, svc):
    manager = svc["manager"]  # a User holding team.manage_access
    assert set(read(manager)()[0]) == ACCESS
    holder, gate = held(
        harness,
        lambda: access_services.set_permission_override(SYSTEM, manager, OverrideSpec("team.manage_access", "deny")),
    )
    during = harness.start("reader", read(manager)).result()
    assert not gate.release.is_set() and set(during[0]) == ACCESS  # the committed grant still holds
    gate.open()
    holder.result()
    after = read(manager)()
    assert all(set(r) == BASIC for r in after)
    evidence("manage_access revoked: the next request gets only the basic fields")


def test_a_grant_of_the_callers_manage_access_applies_on_the_next_request(harness, svc):
    user = svc["user"]
    holder, gate = held(
        harness,
        lambda: access_services.set_permission_override(SYSTEM, user, OverrideSpec("team.manage_access", "grant")),
    )
    during = harness.start("reader", read(user)).result()
    assert not gate.release.is_set() and all(set(r) == BASIC for r in during)
    gate.open()
    holder.result()
    assert all(set(r) == ACCESS for r in read(user)())
    evidence("manage_access granted: basic during the change, access fields on the next request")
