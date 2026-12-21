"""
Creating another workspace (``create_additional_workspace``, Stage 10 step 6) on separate PostgreSQL
connections. Every race really overlaps: the first call is stopped while it holds its locks (or its
uncommitted rows), and the test waits until PostgreSQL itself (pg_blocking_pids) reports the second
one blocked by it, or, where the point is that it must NOT wait, lets it finish while the first is
still held. No sleeping.

The account's row lock (FOR NO KEY UPDATE) is what keeps the self-service limit: a second creation
by the same account waits for it, then counts again.
"""

import time

import pytest
from django.core import mail
from django.db import transaction
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.tests.conftest import catalog  # noqa: F401
from apps.access.tests.pg.concurrency import evidence, sql
from apps.access.tests.pg.test_pg_retry import attempts_of
from apps.accounts import provisioning
from apps.accounts.models import Company, CompanyMembership, User
from apps.accounts.provisioning import ProvisioningError, create_additional_workspace, created_workspace_count
from apps.authn import jwt, services, sessions
from apps.common import retry
from apps.invitations import services as invitations

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

PASSWORD = "Sufficiently-long-9x"
NEW_PASSWORD = "Another-strong-pass-42"
SYSTEM = Actor.system()


@pytest.fixture(autouse=True)
def _enabled(settings, catalog):  # noqa: F811
    settings.WORKSPACE_CREATION_ENABLED = True
    settings.SELF_REGISTRATION_ENABLED = True
    mail.outbox.clear()


def verified(email):
    user = User.objects.create_user(email=email, password=PASSWORD)
    User.objects.filter(pk=user.pk).update(email_verified_at=timezone.now())
    return User.objects.get(pk=user.pk)


@pytest.fixture
def me(transactional_db):
    return verified("me@example.com")


def create(user, name="Acme"):
    return lambda: create_additional_workspace(User.objects.get(pk=user.pk), name)


def code(error):
    return getattr(error, "code", None) if error is not None else None


def held(harness, fn):
    """Run ``fn`` in a transaction and pause after it, holding what it locked."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            result = fn()
            gate.pause()
        return result

    worker = harness.start("first", run)
    harness.wait_reached(gate, worker)
    return worker, gate


def paused_creation(harness, user, name="Acme", at="created_workspace_count"):
    """A creation stopped (its account row locked) just after counting."""
    return harness.start_paused("first", create(user, name), provisioning, at, when="after")


# --- the limit under real concurrency ----------------------------------------------------------------------


def test_two_creations_at_two_only_one_wins(harness, me):
    for n in range(2):
        create_additional_workspace(me, f"W{n}")
    holder, gate = paused_creation(harness, me, "Third")
    waiter = harness.start("second", create(me, "Fourth"))
    state = harness.blocked_or_done(waiter, holder)
    gate.open()
    (first, first_error), (second, second_error) = holder.outcome(), waiter.outcome()
    assert created_workspace_count(me) == 3  # never 4
    assert first_error is None and code(second_error) == "workspace_limit_reached"
    assert state == "blocked"  # it waited for the account row
    evidence("two creations at 2 of 3: the second waited for the account row, then counted 3 and was refused")


def test_five_parallel_creations_make_exactly_three(harness, me):
    holder, gate = held(harness, lambda: sql("SELECT 1 FROM accounts_user WHERE id = %s FOR UPDATE", [me.pk]))
    waiters = [harness.start(f"creator-{n}", create(me, f"W{n}")) for n in range(5)]
    queue = {holder.pid} | {w.pid for w in waiters}
    for waiter in waiters:  # all five queued on the account row at once
        # PostgreSQL queues later waiters for a row lock behind the first waiter (its tuple lock), so
        # pg_blocking_pids names the holder or another queued creator.
        deadline = time.monotonic() + 20
        while not (set(harness.blockers(waiter)) & queue):
            assert not waiter.done.is_set(), waiter.outcome()
            assert time.monotonic() < deadline, f"{waiter.name} never queued"
            time.sleep(0.01)  # pacing of the poll, not a correctness assumption
    gate.open()
    holder.result()
    outcomes = [w.outcome() for w in waiters]
    assert sum(error is None for _, error in outcomes) == 3
    assert sorted(code(e) for _, e in outcomes if e is not None) == ["workspace_limit_reached"] * 2
    assert Company.objects.filter(created_by=me).count() == 3 == created_workspace_count(me)
    evidence("five creations queued together: exactly three made, two refused")


# --- against a deactivation, both orders ----------------------------------------------------------------------


def test_a_creation_waiting_for_a_deactivation_is_refused(harness, me):
    holder, gate = held(harness, lambda: User.objects.filter(pk=me.pk).update(is_active=False))
    waiter = harness.start("second", create(me))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    assert code(waiter.failure()) == "account_inactive"  # re-checked on the committed row
    assert not Company.objects.exists() and not CompanyMembership.objects.exists()
    evidence("creation waiting for a deactivation: refused, nothing written")


def test_a_deactivation_waiting_for_a_creation_applies_after_it(harness, me):
    holder, gate = paused_creation(harness, me)
    waiter = harness.start("second", lambda: User.objects.filter(pk=me.pk).update(is_active=False))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    assert waiter.result() == 1
    assert Company.objects.get().created_by_id == me.pk and User.objects.get(pk=me.pk).is_active is False
    evidence("deactivation waiting for a creation: the workspace exists, then the account is inactive")


# --- against the session paths that lock the account row ------------------------------------------------------


def test_a_creation_waiting_for_a_refresh_both_succeed(harness, me):
    pair = sessions.login(me.email, PASSWORD, "client")
    holder, gate = harness.start_paused("first", lambda: sessions.refresh(pair["refresh"]), jwt, "new_pair", when="before")
    waiter = harness.start("second", create(me))
    harness.wait_blocked(waiter, holder)
    gate.open()
    assert set(holder.result()) == {"access", "refresh"}
    waiter.result()
    assert created_workspace_count(me) == 1
    evidence("creation waiting for a refresh: both succeed, no deadlock")


def test_a_refresh_waiting_for_a_creation_both_succeed(harness, me):
    pair = sessions.login(me.email, PASSWORD, "client")
    holder, gate = paused_creation(harness, me)
    waiter = harness.start("second", lambda: sessions.refresh(pair["refresh"]))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    assert set(waiter.result()) == {"access", "refresh"}
    evidence("refresh waiting for a creation: both succeed")


def test_a_creation_waiting_for_a_password_change_both_succeed(harness, me):
    holder, gate = harness.start_paused(
        "first", lambda: services.change_password(User.objects.get(pk=me.pk), PASSWORD, NEW_PASSWORD),
        sessions, "blacklist_outstanding", when="before",
    )
    waiter = harness.start("second", create(me))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    waiter.result()
    after = User.objects.get(pk=me.pk)
    assert after.check_password(NEW_PASSWORD) and after.credentials_version == 1
    assert created_workspace_count(me) == 1
    evidence("creation waiting for a password change: both succeed, the change holds")


def test_a_password_change_waiting_for_a_creation_both_succeed(harness, me):
    holder, gate = paused_creation(harness, me)
    waiter = harness.start("second", lambda: services.change_password(User.objects.get(pk=me.pk), PASSWORD, NEW_PASSWORD))
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    waiter.result()
    assert User.objects.get(pk=me.pk).credentials_version == 1 and created_workspace_count(me) == 1
    evidence("password change waiting for a creation: both succeed")


# --- paths that must NOT wait for a creation --------------------------------------------------------------------


def test_an_invitation_acceptance_for_the_same_account_does_not_wait(harness, me):
    other = Company.objects.create(name="Elsewhere", slug="elsewhere")
    admin = CompanyMembership.objects.create(company=other, user=verified("boss@example.com"),
                                             status="active", access_level="admin", joined_at=timezone.now())
    token = invitations.create_invitation(Actor.api(admin), other.pk, me.email).token
    holder, gate = paused_creation(harness, me)
    accepter = harness.start("accepter", lambda: invitations.accept_invitation(token, user=User.objects.get(pk=me.pk)))
    joined = accepter.result()  # finishes while the creation still holds the account row
    assert not gate.release.is_set()
    assert (joined.company_id, joined.status) == (other.pk, "active")
    gate.open()
    holder.result()
    assert CompanyMembership.objects.filter(user=me, status="active").count() == 2
    evidence("invitation acceptance during a creation by the same account: no wait (KEY SHARE vs NO KEY UPDATE)")


# --- an emailed invitation acceptance by an UNVERIFIED signed-in account (integration audit) ---------------
#
# The acceptance writes email_verified_at on the account row (last, under the company and invitation
# locks); creation locks that same row FOR NO KEY UPDATE first and needs nothing else that exists. So one
# really waits for the other on the account row, in either order, and neither waits on anything the
# other will need: no cycle. Both orders are measured with pg_blocking_pids.


def unverified_invitee(email="unverified@example.com"):
    from apps.invitations.tests.helpers import emailed

    user = User.objects.create_user(email=email, password=PASSWORD)
    other = Company.objects.create(name="Elsewhere", slug="elsewhere")
    admin = CompanyMembership.objects.create(company=other, user=verified("boss@example.com"),
                                             status="active", access_level="admin", joined_at=timezone.now())
    result = invitations.create_invitation(Actor.api(admin), other.pk, email)
    return user, other, emailed(result)


def test_a_creation_waits_for_an_emailed_acceptance_and_then_sees_the_verification(harness, transactional_db):
    """Acceptance first: held right after its verification UPDATE (the account row is locked, the
    verification not yet committed). The creation blocks on that row, then re-reads it, finds the
    email verified, and creates the workspace."""
    user, other, token = unverified_invitee()
    holder, gate = harness.start_paused(
        "first", lambda: invitations.accept_invitation(token, user=User.objects.get(pk=user.pk)),
        invitations, "_record_email_verified", when="after",
    )
    creator = harness.start("second", create(user, "Mine"))
    harness.wait_blocked(creator, holder)  # a real row-lock wait on accounts_user
    assert sql("SELECT email_verified_at FROM accounts_user WHERE id = %s", [user.pk]) == [(None,)]  # not yet committed
    gate.open()
    joined = holder.result()
    workspace = creator.result()
    assert (joined.company_id, joined.status) == (other.pk, "active")
    assert workspace.company.created_by_id == user.pk and created_workspace_count(user) == 1
    assert User.objects.get(pk=user.pk).email_verified_at is not None
    evidence("creation waited for an emailed acceptance's verification write, then succeeded")


def test_an_emailed_acceptance_waits_for_a_refused_creation_and_still_verifies(harness, transactional_db):
    """Creation first: held after locking the account row, just as it refuses (email_not_verified).
    The acceptance (holding its company and invitation locks) blocks on the account row at its
    verification UPDATE, then completes once the creation rolls back."""
    user, other, token = unverified_invitee()
    holder, gate = harness.start_paused("first", create(user, "Mine"), provisioning, "ProvisioningError", when="before")
    accepter = harness.start("second", lambda: invitations.accept_invitation(token, user=User.objects.get(pk=user.pk)))
    harness.wait_blocked(accepter, holder)
    waiting = harness.waiting_query(accepter)
    assert "accounts_user" in waiting and "email_verified_at" in waiting  # blocked at the verification write
    gate.open()
    assert code(holder.failure()) == "email_not_verified"
    joined = accepter.result()
    assert (joined.company_id, joined.status) == (other.pk, "active")
    assert User.objects.get(pk=user.pk).email_verified_at is not None
    assert created_workspace_count(user) == 0
    evidence("emailed acceptance waited for a creation holding the account row; no deadlock")


def test_a_registration_completion_does_not_wait(harness, me):
    services.request_registration("new@example.com")
    token = mail.outbox[-1].body.split("token=")[1].split()[0]
    holder, gate = paused_creation(harness, me, "Mine")
    registrar = harness.start("registrar", lambda: services.complete_registration(token, PASSWORD, workspace_name="Theirs"))
    registrar.result()
    assert not gate.release.is_set()
    gate.open()
    holder.result()
    assert dict(Company.objects.values_list("name", "created_by_id")) == {"Mine": me.pk, "Theirs": None}
    evidence("registration completion during a creation: no wait, its workspace keeps a NULL creator")


def test_the_same_name_by_two_accounts_gets_distinct_addresses(harness, me):
    other = verified("other@example.com")
    holder, gate = harness.start_paused("first", create(me, "Acme"), provisioning, "_create_company", when="after")
    waiter = harness.start("second", create(other, "Acme"))
    harness.wait_blocked(waiter, holder)  # waiting on the uncommitted "acme" slug
    gate.open()
    holder.result()
    waiter.result()
    assert dict(Company.objects.values_list("created_by__email", "slug")) == {
        "me@example.com": "acme", "other@example.com": "acme-2"}
    evidence("same name by two accounts: the second waited on the slug, then took acme-2")


# --- a real deadlock, retried ---------------------------------------------------------------------------------


def test_a_creation_is_retried_after_a_real_deadlock(harness, me, monkeypatch):
    """A rogue session holds an uncommitted company with the slug the creation wants, then asks for
    the account row the creation holds: a real cycle. PostgreSQL aborts the creation (the first
    waiter), and the retry reruns all of it: lock, checks, count, creation."""
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)
    tries = attempts_of(harness, provisioning, "provision_workspace")
    gate = harness.gate()

    def rogue():
        with transaction.atomic():
            Company.objects.create(name="Acme", slug="acme")
            gate.pause()
            sql("SELECT 1 FROM accounts_user WHERE id = %s FOR UPDATE", [me.pk])

    other = harness.start("rogue", rogue)
    harness.wait_reached(gate, other)
    service = harness.start("service", create(me, "Acme"))
    harness.wait_blocked(service, by=other)  # the creation holds the account row, waits on the slug
    gate.open()
    other.result()
    workspace = service.result()
    assert len(tries) == 2  # the first attempt was the deadlock victim, the second succeeded
    assert workspace.company.slug == "acme-2" and created_workspace_count(me) == 1
    evidence("real deadlock: the creation was retried once and succeeded")


# --- the column, enforced by PostgreSQL ---------------------------------------------------------------------------


def test_the_database_refuses_an_unknown_creator(transactional_db, me):
    from django.db import IntegrityError

    create_additional_workspace(me, "Mine")
    with pytest.raises(IntegrityError), transaction.atomic():  # the deferred foreign key, at commit
        sql("UPDATE accounts_company SET created_by_id = %s", ["00000000-0000-0000-0000-000000000001"])
    assert Company.objects.get().created_by_id == me.pk
    indexed = sql("SELECT indexdef FROM pg_indexes WHERE tablename = 'accounts_company' AND indexdef LIKE '%%created_by_id%%'")
    assert len(indexed) == 1  # the count's lookup is indexed
