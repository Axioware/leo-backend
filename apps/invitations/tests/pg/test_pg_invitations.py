"""
Invitations on separate PostgreSQL connections. Every race makes the operations
genuinely overlap and says how: the first call is stopped while it holds the
company row lock (or between two steps of a deadlock), and the test waits until
PostgreSQL itself (pg_blocking_pids) reports the second call blocked by it. Nothing
relies on sleeping.
"""

import threading

import pytest
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog
from apps.access.services import change_access_level
from apps.access.tests.pg.concurrency import evidence, sql, sqlstate
from apps.access.tests.pg.test_pg_retry import attempts_of, deadlocked
from apps.accounts.models import CompanyMembership, JobRole, User
from apps.common import retry
from apps.invitations import services
from apps.invitations.models import Invitation, InvitationJobRole
from apps.invitations.tests.helpers import emailed

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

SYSTEM = Actor.system()
PASSWORD = "Sufficiently-long-9x"


def invite(ivt, who="admin", email="newbie@example.com", **kwargs):
    return services.create_invitation(Actor.api(ivt[who]), ivt["c1"].pk, email, **kwargs)


def accept(token, **kwargs):
    """A brand-new account accepts: pass the EMAILED link (Step 8: the copy link cannot create one)."""
    kwargs.setdefault("password", PASSWORD)
    return lambda: services.accept_invitation(token, **kwargs)


def race(harness, first, second, module, name, when):
    """Hold ``first`` inside its locks at ``module.name``; ``second`` must block on it."""
    holder, gate = harness.start_paused("first", first, module, name, when=when)
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.outcome(), waiter.outcome()


def code(error):
    return None if error is None else error.code


def whole_membership_history(membership_id):
    """The audit rows of one membership, in order, and whether they are 1..n."""
    rows = list(
        AccessChangeLog.objects.filter(target_id=membership_id)
        .order_by("sequence").values_list("sequence", "kind")
    )
    assert [s for s, _ in rows] == list(range(1, len(rows) + 1))
    return [k for _, k in rows]


def people(email="newbie@example.com"):
    return User.objects.filter(email=email).count(), CompanyMembership.objects.filter(
        user__email=email
    ).count()


# --- acceptance against acceptance, revoke, resend -----------------------------------------------


def test_two_acceptances_of_one_link_only_one_wins(harness, ivt):
    result = invite(ivt, "mgr", permissions=[{"code": "leads.delete", "effect": "grant"}])
    mailed = emailed(result)
    (won, _), (lost, error) = race(
        harness, accept(mailed), accept(mailed, first_name="Second"),
        services, "set_membership_status", "before",
    )
    assert code(error) == "invitation_used" and lost is None
    assert won is not None
    assert people() == (1, 1)  # one account, one membership: the loser's user was never created
    invitation = Invitation.objects.get(pk=result.invitation.pk)
    assert invitation.state == "accepted" and invitation.membership_id == won.pk
    assert whole_membership_history(won.pk) == ["created", "grant", "status"]
    assert User.objects.get(email="newbie@example.com").first_name == ""


def test_an_acceptance_waits_for_a_revoke_and_then_refuses(harness, ivt):
    result = invite(ivt)
    revoke = lambda: services.revoke_invitation(
        Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk
    )
    (revoked, _), (_, error) = race(
        harness, revoke, accept(emailed(result)), services, "_locked_invitation", "after"
    )
    assert revoked.state == "revoked" and code(error) == "invitation_revoked"
    assert people() == (0, 0)


def test_a_revoke_after_an_acceptance_finds_it_used(harness, ivt):
    result = invite(ivt)
    revoke = lambda: services.revoke_invitation(
        Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk
    )
    (membership, _), (_, error) = race(
        harness, accept(emailed(result)), revoke, services, "set_membership_status", "before"
    )
    assert code(error) == "invitation_not_pending"
    assert Invitation.objects.get(pk=result.invitation.pk).state == "accepted"
    assert CompanyMembership.objects.get(pk=membership.pk).status == "active"


def test_an_acceptance_that_overlaps_a_resend_uses_the_dead_link_in_vain(harness, ivt):
    """The caller found the row by its digest, then the resend replaced it before the lock."""
    result = invite(ivt)
    resend = lambda: services.resend_invitation(
        Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk
    )
    (fresh, _), (_, error) = race(
        harness, resend, accept(emailed(result)), services, "_locked_invitation", "after"
    )
    assert code(error) == "invitation_not_found"
    assert people() == (0, 0)
    assert accept(emailed(fresh))().status == "active"  # the new links work


def test_an_acceptance_first_then_a_resend_finds_it_used(harness, ivt):
    result = invite(ivt)
    resend = lambda: services.resend_invitation(
        Actor.api(ivt["admin"]), ivt["c1"].pk, result.invitation.pk
    )
    (membership, _), (_, error) = race(
        harness, accept(emailed(result)), resend, services, "set_membership_status", "before"
    )
    assert code(error) == "invitation_not_pending" and membership.status == "active"


# --- acceptance against the inviter's authority (Stage 8.1) ---------------------------------------------


def test_a_demotion_committing_first_stops_the_acceptance(harness, ivt):
    result = invite(ivt, "mgr", permissions=[{"code": "leads.delete", "effect": "grant"}])
    demote = lambda: change_access_level(SYSTEM, ivt["mgr"], "read_only")
    (changed, _), (_, error) = race(
        harness, demote, accept(emailed(result)), access_services, "_log", "before"
    )
    assert changed is not None and code(error) == "inviter_not_authorized"
    assert people() == (0, 0)
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"


def test_an_acceptance_committing_first_is_not_undone_by_a_later_demotion(harness, ivt):
    result = invite(ivt, "mgr", permissions=[{"code": "leads.delete", "effect": "grant"}])
    demote = lambda: change_access_level(SYSTEM, ivt["mgr"], "read_only")
    (membership, _), (changed, error) = race(
        harness, accept(emailed(result)), demote, services, "set_membership_status", "before"
    )
    assert error is None and changed is not None
    assert CompanyMembership.objects.get(pk=membership.pk).status == "active"
    assert whole_membership_history(membership.pk) == ["created", "grant", "status"]


def test_a_creation_waits_for_a_demotion_and_is_judged_afterwards(harness, ivt):
    demote = lambda: change_access_level(SYSTEM, ivt["mgr"], "read_only")
    create = lambda: invite(ivt, "mgr", permissions=[{"code": "leads.delete", "effect": "grant"}])
    (_, _), (_, error) = race(harness, demote, create, access_services, "_log", "before")
    assert isinstance(error, AccessDenied) and error.code == "not_authorized"
    assert not Invitation.objects.exists()


# --- creation against creation ------------------------------------------------------------------------------


def test_two_invitations_for_one_address_only_one_is_created(harness, ivt):
    first = lambda: invite(ivt, "admin", "same@example.com")
    second = lambda: invite(ivt, "mgr", "SAME@example.com")
    (made, _), (_, error) = race(harness, first, second, services, "_expire_stale", "before")
    assert made is not None and code(error) == "duplicate_invitation"
    assert Invitation.objects.filter(email="same@example.com", state="pending").count() == 1


def test_an_invitation_and_a_membership_for_the_same_address_do_not_both_happen(harness, ivt):
    """Creation waits for an acceptance that is in flight, then sees the member."""
    result = invite(ivt, email="who@example.com")
    again = lambda: invite(ivt, "mgr", "who@example.com")
    (membership, _), (_, error) = race(
        harness, accept(emailed(result)), again, services, "set_membership_status", "before"
    )
    assert code(error) == "already_member" and membership.status == "active"


# --- the database itself ----------------------------------------------------------------------------------------


def raw_invitation(ivt, **fields):
    row = dict(
        company_id=ivt["c1"].pk, email="raw@example.com", invited_by_id=ivt["admin"].pk,
        access_level="user", permissions=[], token_digest="d" * 64, state="pending",
        expires_at=timezone.now(), created_at=timezone.now(), updated_at=timezone.now(),
    )
    row.update(fields)
    with transaction.atomic():
        return Invitation.objects.bulk_create([Invitation(**row)])[0]


def test_the_database_allows_one_pending_invitation_per_address(ivt):
    raw_invitation(ivt, token_digest="a" * 64)
    with pytest.raises(IntegrityError):
        raw_invitation(ivt, token_digest="b" * 64)
    raw_invitation(ivt, token_digest="c" * 64, email="other@example.com")
    raw_invitation(ivt, token_digest="e" * 64, state="expired")  # only PENDING is unique
    raw_invitation(ivt, token_digest="f" * 64, state="expired")


def test_the_database_keeps_digests_unique(ivt):
    raw_invitation(ivt, email="a@example.com")
    with pytest.raises(IntegrityError):
        raw_invitation(ivt, email="b@example.com")


def test_composite_foreign_keys_keep_everything_in_one_company(ivt):
    with pytest.raises(IntegrityError):
        raw_invitation(ivt, invited_by_id=ivt["other"].pk)  # a membership of company two
    invitation = raw_invitation(ivt)
    with pytest.raises(IntegrityError), transaction.atomic():
        InvitationJobRole.objects.create(
            company_id=ivt["c1"].pk, invitation=invitation, job_role=ivt["other_role"]
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        Invitation.objects.filter(pk=invitation.pk).update(
            state="accepted", accepted_at=timezone.now(), membership=ivt["other"]
        )
    InvitationJobRole.objects.create(
        company_id=ivt["c1"].pk, invitation=invitation, job_role=ivt["sales"]
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"state": "accepted"},  # accepted without a membership
        {"state": "revoked"},  # revoked without who and when
        {"state": "pending", "accepted_at": "now"},
        {"state": "bogus"},
        {"access_level": "root"},
        {"email": ""},
    ],
)
def test_the_database_refuses_inconsistent_states(ivt, fields):
    fields = {k: (timezone.now() if v == "now" else v) for k, v in fields.items()}
    with pytest.raises(IntegrityError):
        raw_invitation(ivt, **fields)


# --- real deadlocks, retried --------------------------------------------------------------------------------------


@pytest.fixture
def retrying(monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)


def held(member):
    return ("accounts_companymembership", member.pk)


def test_creation_is_retried_after_a_real_deadlock(harness, ivt, retrying):
    tries = attempts_of(harness, services, "_lock_company")
    other, service, waiting = deadlocked(
        harness, ivt, lambda: invite(ivt, "inviter", "retry@example.com"),
        held_row=held(ivt["inviter"]),
    )
    other.result()
    result = service.result()
    assert result.invitation.email == "retry@example.com"
    assert Invitation.objects.filter(email="retry@example.com").count() == 1
    assert len(tries) == 2  # the first attempt was the deadlock victim
    evidence("invitation creation retried after a real deadlock")


def test_acceptance_is_retried_after_a_real_deadlock_with_one_account(harness, ivt, retrying):
    result = invite(ivt, "mgr", "again@example.com", permissions=[{"code": "leads.delete", "effect": "grant"}])
    tries = attempts_of(harness, services, "_lock_company")
    other, service, waiting = deadlocked(
        harness, ivt, accept(emailed(result)), held_row=held(ivt["mgr"])
    )
    other.result()
    membership = service.result()
    assert membership.status == "active"
    assert len(tries) == 2
    assert people("again@example.com") == (1, 1)  # the first attempt's account was rolled back
    assert whole_membership_history(membership.pk) == ["created", "grant", "status"]


@pytest.mark.parametrize("which", ["resend", "revoke"])
def test_resend_and_revoke_are_retried(harness, ivt, retrying, which):
    result = invite(ivt, "inviter", "r@example.com")
    call = {
        "resend": lambda: services.resend_invitation(Actor.api(ivt["inviter"]), ivt["c1"].pk, result.invitation.pk),
        "revoke": lambda: services.revoke_invitation(Actor.api(ivt["inviter"]), ivt["c1"].pk, result.invitation.pk),
    }[which]
    tries = attempts_of(harness, services, "_lock_company")
    other, service, _ = deadlocked(harness, ivt, call, held_row=held(ivt["inviter"]))
    other.result()
    service.result()
    assert len(tries) == 2
    state = Invitation.objects.get(pk=result.invitation.pk).state
    assert state == ("pending" if which == "resend" else "revoked")


def test_a_deadlock_in_the_callers_transaction_is_not_retried(harness, ivt, retrying):
    def outer():
        with transaction.atomic():
            return invite(ivt, "inviter", "outer@example.com")

    other, service, _ = deadlocked(harness, ivt, outer, held_row=held(ivt["inviter"]))
    other.result()
    assert sqlstate(service.failure()) == "40P01"
    assert not Invitation.objects.exists()
