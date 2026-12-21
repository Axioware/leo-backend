"""
The profile write (``update_profile``, PATCH /api/v1/auth/me/) and the workspace list on separate
PostgreSQL connections (Stage 10, step 5). Each race really overlaps: the first call is stopped
while it holds its locks, and the test waits until PostgreSQL itself (pg_blocking_pids) reports the
profile write blocked by it. The profile write is ONE conditional UPDATE in autocommit, so it holds
no lock while it waits: it cannot be part of a deadlock cycle, and it never needs a retry.
"""

import pytest
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.tests.drf_support import jwt_client
from apps.access.tests.pg.concurrency import evidence
from apps.accounts.models import Company, CompanyMembership, User
from apps.accounts.services import ProfileError, active_workspaces, update_profile
from apps.authn import jwt, services, sessions
from apps.authn.models import EmailToken
from apps.authn.tests.helpers import PASSWORD

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

NEW_PASSWORD = "Another-strong-pass-42"
SYSTEM = Actor.system()


@pytest.fixture
def person(transactional_db):
    return User.objects.create_user(email="person@example.com", password=PASSWORD, first_name="Alex")


def stored(person):
    return User.objects.get(pk=person.pk)


def paused(harness, fn, module, name, when="before"):
    """Run ``fn`` until ``module.name`` is called, and hold it there (its locks held)."""
    return harness.start_paused("first", fn, module, name, when=when)


def held(harness, fn):
    """Run ``fn`` in a transaction and pause after it, holding whatever it locked."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            result = fn()
            gate.pause()
        return result

    worker = harness.start("first", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def blocked_profile_write(harness, holder, instance, changes):
    waiter = harness.start("second", lambda: update_profile(instance, changes))
    harness.wait_blocked(waiter, holder)
    return waiter


# --- a profile edit racing a password change, a revocation, a verification, a deactivation ---------------


def test_a_profile_edit_waiting_for_a_reset_keeps_the_new_password(harness, person):
    stale = stored(person)  # the request authenticated before the reset committed
    token = services.issue_token(person, EmailToken.Purpose.PASSWORD_RESET).token
    holder, gate = paused(harness, lambda: services.reset_password(token, NEW_PASSWORD), sessions, "blacklist_outstanding")
    waiter = blocked_profile_write(harness, holder, stale, {"first_name": "Sam"})
    gate.open()
    holder.result()
    waiter.result()
    after = stored(person)
    assert after.check_password(NEW_PASSWORD) and not after.check_password(PASSWORD)
    assert after.credentials_version == 1 and after.first_name == "Sam"
    evidence("profile edit waiting for a reset: new password and version kept, name applied")


def test_a_profile_edit_waiting_for_a_revocation_keeps_it(harness, person):
    stale = stored(person)
    holder, gate = paused(harness, lambda: sessions.revoke_all_sessions(person), sessions, "blacklist_outstanding")
    waiter = blocked_profile_write(harness, holder, stale, {"phone": "5550100"})
    gate.open()
    holder.result()
    waiter.result()
    after = stored(person)
    assert after.credentials_version == 1 and after.phone == "5550100"
    evidence("profile edit waiting for a revocation: the revocation holds")


def test_a_profile_edit_waiting_for_a_verification_keeps_it(harness, person):
    stale = stored(person)
    token = services.issue_token(person, EmailToken.Purpose.VERIFY_EMAIL).token
    holder, gate = paused(harness, lambda: services.verify_email(token), services, "consume_token", when="after")
    waiter = blocked_profile_write(harness, holder, stale, {"last_name": "Lee"})
    gate.open()
    holder.result()
    waiter.result()
    after = stored(person)
    assert after.email_verified_at is not None and after.last_name == "Lee"
    evidence("profile edit waiting for a verification: the verification holds")


def test_a_profile_edit_waiting_for_a_deactivation_is_refused(harness, person):
    stale = stored(person)  # still says active
    holder, gate = held(harness, lambda: User.objects.filter(pk=person.pk).update(is_active=False))
    waiter = blocked_profile_write(harness, holder, stale, {"first_name": "Sam"})
    gate.open()
    holder.result()
    error = waiter.failure()  # PostgreSQL re-checked is_active on the committed row
    assert isinstance(error, ProfileError) and error.code == "account_inactive"
    after = stored(person)
    assert after.is_active is False and after.first_name == "Alex"
    evidence("profile edit waiting for a deactivation: refused, the account stays inactive")


# --- against the session paths that lock the user row ------------------------------------------------------


def test_a_profile_edit_waiting_for_a_refresh_both_succeed(harness, person):
    pair = sessions.login("person@example.com", PASSWORD, "client")
    holder, gate = paused(harness, lambda: sessions.refresh(pair["refresh"]), jwt, "new_pair")
    waiter = blocked_profile_write(harness, holder, stored(person), {"first_name": "Sam"})
    gate.open()
    successor = holder.result()
    waiter.result()
    assert set(successor) == {"access", "refresh"}
    after = stored(person)
    assert after.first_name == "Sam" and after.credentials_version == 0
    sessions.refresh(successor["refresh"])  # the session lives on: a profile edit ends nothing
    evidence("profile edit waiting for a refresh: both succeed, no deadlock")


def test_a_refresh_waiting_for_a_profile_edit_both_succeed(harness, person):
    pair = sessions.login("person@example.com", PASSWORD, "client")
    holder, gate = held(harness, lambda: update_profile(stored(person), {"first_name": "Sam"}))
    waiter = harness.start("second", lambda: sessions.refresh(pair["refresh"]))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    assert set(waiter.result()) == {"access", "refresh"}
    assert stored(person).first_name == "Sam"
    evidence("refresh waiting for a profile edit: both succeed")


def test_two_profile_edits_at_once_both_succeed(harness, person):
    holder, gate = held(harness, lambda: update_profile(stored(person), {"first_name": "First"}))
    waiter = blocked_profile_write(harness, holder, stored(person), {"first_name": "Second", "phone": "5550100"})
    gate.open()
    holder.result()
    waiter.result()
    after = stored(person)
    assert (after.first_name, after.phone) == ("Second", "5550100")  # the later write wins, nothing lost
    evidence("two profile edits: both succeed, the later one wins")


# --- reading never waits for an access change ------------------------------------------------------------


def test_the_workspace_list_does_not_wait_for_an_access_change(harness, person):
    company = Company.objects.create(name="Alpha", slug="alpha")
    membership = CompanyMembership.objects.create(
        company=company, user=person, status="active", access_level="user", joined_at=timezone.now()
    )
    holder, gate = paused(
        harness, lambda: access_services.change_access_level(SYSTEM, membership, "read_only"), access_services, "_log",
    )
    url = reverse("auth-me-workspaces")
    reader = harness.start("reader", lambda: jwt_client(person).get(url).json())
    seen = reader.result()  # finishes while the change still holds the company and membership locks
    assert not gate.release.is_set()
    assert [i["membership"]["access_level"] for i in seen["results"]] == ["user"]  # the committed state
    gate.open()
    holder.result()
    assert [m.access_level for m in active_workspaces(stored(person))] == ["read_only"]
    evidence("workspace list during an access change: answered at once, committed state")
