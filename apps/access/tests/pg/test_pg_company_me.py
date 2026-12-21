"""
GET /api/v1/companies/{company_id}/me/ on PostgreSQL (Stage 10, step 5): it only reads, so it never
waits for an access change that holds the company and membership locks; it answers with the
committed state, and the next request shows the change. A removal takes effect on the next request.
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


def path(membership):
    return reverse("company-me", kwargs={"company_id": membership.company_id})


def read(membership):
    return lambda: jwt_client(membership.user).get(path(membership)).json()


def enforced(membership):
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=membership.pk)).values)


def test_it_does_not_wait_for_an_access_level_change(harness, svc):
    user = svc["user"]
    holder, gate = harness.start_paused(
        "first", lambda: access_services.change_access_level(SYSTEM, user, "read_only"), access_services, "_log",
        when="before",
    )
    seen = harness.start("reader", read(user)).result()  # done while the locks are still held
    assert not gate.release.is_set()
    assert seen["membership"]["access_level"] == "user" and seen["permissions"]["leads.create"] is True
    gate.open()
    holder.result()
    after = read(user)()
    assert after["membership"]["access_level"] == "read_only" and after["permissions"] == enforced(user)
    evidence("company me during a level change: answered at once, committed state, then the new one")


def test_it_does_not_wait_for_a_permission_change(harness, svc):
    user = svc["user"]
    holder, gate = harness.start_paused(
        "first", lambda: access_services.set_permission_override(SYSTEM, user, OverrideSpec("leads.delete", "grant")),
        access_services, "_log", when="before",
    )
    seen = harness.start("reader", read(user)).result()
    assert not gate.release.is_set() and seen["permissions"]["leads.delete"] is False
    gate.open()
    holder.result()
    after = read(user)()
    assert after["permissions"]["leads.delete"] is True and after["permissions"] == enforced(user)
    evidence("company me during a permission change: answered at once, then the new value")


def test_a_removal_takes_effect_on_the_next_request(svc):
    user = svc["user"]
    client = jwt_client(user.user)
    assert client.get(path(user)).status_code == 200
    access_services.set_membership_status(SYSTEM, user, "removed")
    assert client.get(path(user)).status_code == 404
    workspaces = client.get(reverse("auth-me-workspaces")).json()
    assert workspaces["count"] == 0
