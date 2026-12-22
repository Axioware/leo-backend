"""
Stage 11.3, Phase 4: member removal with invitation TAKEOVER, on separate PostgreSQL connections.

The removal (company lock -> target, actor -> per invitation: the invitation, the rehearsal's
permission share-locks) overlaps for real with:
  S1  acceptance of an invitation through an OLD link;
  S2  send-link;
  S3  another Admin's resend;
  S4  the permission catalog sync retiring a permission the invitation stores;
  S5  lock-order evidence and a real deadlock (whole-removal retry; no email from a failed attempt).

Both orders are forced for each race. Emails here are real: they go out on the real commit
(locmem outbox, shared by the worker threads), so "after commit only" is observed, not modelled.
Deadlock retry is off (conftest) except where a test turns it on.
"""

import time

import pytest
from django.core import mail

from apps.access import catalog_sync
from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.models import AccessChangeLog, Permission
from apps.access.tests.pg.concurrency import WAIT, evidence, sql, sqlstate
from apps.access.tests.pg.test_pg_level_change_vs_sync import without
from apps.access.tests.pg.test_pg_retry import attempts_of, rogue
from apps.accounts.models import Company, CompanyMembership, User
from apps.common import retry
from apps.invitations import services as invitation_services
from apps.invitations import tokens
from apps.invitations.models import Invitation
from apps.invitations.tests.helpers import emailed
from apps.members import removal

from .support import (
    PASSWORD,
    code,
    expected_version,
    fresh,
    invitation_emails,
    invitation_row,
    live,
    locked,
    other_first,
    removal_first,
    remove,
    send,
    token_of,
)

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

RETIRED = "leads.delete"  # a grant an Admin may store on a User invitation


def removed_entries(member):
    return AccessChangeLog.objects.filter(target_id=member.pk, kind="status", new_value="removed").count()


def no_rehearsal_left():
    return not User.objects.filter(email__startswith="rehearsal-").exists()


@pytest.fixture
def inv(svc):
    """``admin2`` (to be removed by ``admin``) sent one plain invitation; both raw links are known."""
    result = send(svc, "admin2", "newbie@example.com")
    svc["inv"] = result.invitation
    svc["copy"] = result.token
    svc["mailed"] = emailed(result)  # the emailed link, as the invitee holds it
    svc["original"] = invitation_row(result.invitation)
    mail.outbox.clear()
    return svc


def take_over(s):
    return remove(s, "admin2", expected=expected_version(s, "admin2"), handover="take_over")


# --- S1: takeover vs acceptance through an old link -------------------------------------------------


def test_s1_acceptance_first_makes_the_removal_plan_stale(harness, inv):
    s = inv
    call = take_over(s)
    holder, waiter = other_first(
        harness, lambda: invitation_services.accept_invitation(s["mailed"], password=PASSWORD), call,
    )
    member = holder.result()
    assert code(waiter.failure()) == "stale_removal_plan"
    assert member.status == "active" and Invitation.objects.get(pk=s["inv"].pk).state == "accepted"
    assert fresh(s["admin2"]).status == "active" and removed_entries(s["admin2"]) == 0
    assert invitation_emails() == [] and no_rehearsal_left()
    evidence("S1 acceptance first: accepted, removal 409, nothing removed")


@pytest.mark.parametrize("link", ["emailed_new_account", "copy_existing_account"])
def test_s1_takeover_first_kills_the_old_link_that_was_in_flight(harness, svc, link):
    s = svc
    if link == "emailed_new_account":  # a new account, through the emailed link
        email = "newbie@example.com"
        result = send(s, "admin2", email)
        held = emailed(result)
        accept = lambda: invitation_services.accept_invitation(held, password=PASSWORD)  # noqa: E731
    else:  # the copy link, by the signed-in owner of an existing account with the invited address
        email = s["other"].user.email
        result = send(s, "admin2", email)
        held = result.token
        accept = lambda: invitation_services.accept_invitation(held, user=s["other"].user)  # noqa: E731
    mail.outbox.clear()
    first, other = removal_first(harness, take_over(s), accept)
    assert first.result().invitations_taken_over == (result.invitation.pk,)
    assert code(other.failure()) == "invitation_not_found"  # its link died when the removal committed
    assert not CompanyMembership.objects.filter(company=s["c1"], user__email=email).exists()
    (message,) = invitation_emails("admin@example.com")
    assert message.to == [email] and live(token_of(message))
    assert not live(result.token) and not live(held)
    evidence(f"S1 takeover first ({link}): the old link was refused under the lock")


# --- S2: takeover vs send-link --------------------------------------------------------------------


def test_s2_send_link_first_then_takeover_replaces_its_link(harness, inv):
    s = inv
    holder, waiter = other_first(harness, lambda: invitation_services.send_invitation_link(s["mailed"]), take_over(s))
    assert holder.result() is None
    taken = waiter.result()
    assert taken.invitations_taken_over == (s["inv"].pk,)
    (sent_link,) = invitation_emails("admin2@example.com")  # send-link: emailed after its own commit
    (takeover,) = invitation_emails("admin@example.com")
    assert not live(token_of(sent_link)) and not live(s["mailed"]) and not live(s["copy"])
    assert live(token_of(takeover)) and takeover.to == ["newbie@example.com"]
    evidence("S2 send-link first: its link replaced by the takeover; exactly one live link, emailed")


def test_s2_takeover_first_send_link_finds_its_link_dead_and_sends_nothing(harness, inv):
    s = inv
    first, other = removal_first(harness, take_over(s), lambda: invitation_services.send_invitation_link(s["mailed"]))
    assert first.result().invitations_taken_over == (s["inv"].pk,)
    assert other.result() is None
    (only,) = invitation_emails()
    assert only.body.startswith("admin@example.com invited you") and live(token_of(only))
    assert not live(s["mailed"]) and not live(s["copy"])
    evidence("S2 takeover first: send-link cancelled under the lock; one email, one live link")


# --- S3: takeover vs another Admin's resend ------------------------------------------------------


def test_s3_resend_first_makes_the_removal_plan_stale(harness, inv):
    s = inv
    admin3 = s["member"](s["c1"], "admin3@example.com", "admin")
    holder, waiter = other_first(
        harness, lambda: invitation_services.resend_invitation(Actor.api(admin3), s["c1"].pk, s["inv"].pk),
        take_over(s),
    )
    holder.result()
    assert code(waiter.failure()) == "stale_removal_plan"
    row = invitation_row(s["inv"])
    assert row["invited_by_id"] == admin3.pk and row["state"] == "pending"
    assert row["token_digest"] != s["original"]["token_digest"]
    assert row["expires_at"] > s["original"]["expires_at"]
    (message,) = invitation_emails()
    assert message.body.startswith("admin3@example.com invited you") and live(token_of(message))
    assert fresh(s["admin2"]).status == "active" and removed_entries(s["admin2"]) == 0
    evidence("S3 resend first: removal 409; admin3 is the inviter")


def test_s3_takeover_first_then_the_resend_takes_it_from_the_admin(harness, inv):
    s = inv
    admin3 = s["member"](s["c1"], "admin3@example.com", "admin")
    first, other = removal_first(
        harness, take_over(s),
        lambda: invitation_services.resend_invitation(Actor.api(admin3), s["c1"].pk, s["inv"].pk),
    )
    first.result()
    resent = other.result()
    row = invitation_row(s["inv"])
    assert row["invited_by_id"] == admin3.pk and row["state"] == "pending"
    (by_admin,) = invitation_emails("admin@example.com")
    (by_admin3,) = invitation_emails("admin3@example.com")
    assert mail.outbox.index(by_admin) < mail.outbox.index(by_admin3)
    assert not live(token_of(by_admin)) and live(token_of(by_admin3)) and live(resent.token)
    assert row["email_token_digest"] == tokens.digest(token_of(by_admin3))
    assert fresh(s["admin2"]).status == "removed" and removed_entries(s["admin2"]) == 1
    evidence("S3 takeover first: then resent by admin3; only the last links work")


# --- S4: takeover vs catalog retirement (and R1) --------------------------------------------------


@pytest.fixture
def stored(svc):
    """``admin2`` sent one invitation storing a grant of RETIRED, so the takeover rehearses it."""
    result = send(svc, "admin2", "granted@example.com", permissions=[{"code": RETIRED, "effect": "grant", "value": ""}])
    svc["inv"], svc["copy"] = result.invitation, result.token
    svc["original"] = invitation_row(result.invitation)
    mail.outbox.clear()
    return svc


def test_s4_retirement_first_fails_the_whole_removal(harness, stored):
    s = stored
    waits = []

    def inspect(waiter):
        waits.append(harness.waiting_query(waiter))

    holder, waiter = other_first(harness, lambda: catalog_sync.sync(without(RETIRED)), take_over(s), inspect=inspect)
    holder.result()
    assert "FOR SHARE" in waits[0] and "access_permission" in waits[0]  # blocked in the rehearsal
    assert code(waiter.failure()) == "permission_retired"
    assert not Permission.objects.get(code=RETIRED).is_active
    assert fresh(s["admin2"]).status == "active" and removed_entries(s["admin2"]) == 0
    assert invitation_row(s["inv"]) == s["original"]  # not taken over, not revoked
    assert invitation_emails() == [] and no_rehearsal_left()
    evidence("S4 retirement first: removal refused permission_retired, nothing changed")


def _accepting_the_taken_over_link_is_refused_as_retired(s):
    (message,) = invitation_emails("admin@example.com")
    with pytest.raises(AccessValidationError) as caught:
        invitation_services.accept_invitation(token_of(message), password=PASSWORD)
    assert caught.value.code == "invitation_cannot_be_applied" and "permission_retired" in caught.value.messages[0]
    assert not User.objects.filter(email="granted@example.com").exists()  # the acceptance rolled back


def test_s4_r1_the_rehearsal_releases_its_locks_before_the_removal_commits(harness, stored):
    """
    R1 (documented limitation, inherited from resend_invitation). The rehearsal's permission
    share-lock lives in a savepoint that always rolls back, so once the rehearsal is over the
    removal holds no lock on the permission. A sync that ARRIVES after the rehearsal (the removal
    paused after the takeover, uncommitted) is not blocked by it at all: it commits first. The
    takeover then commits an invitation that can no longer be applied; acceptance refuses it.
    """
    s = stored
    rem, after_takeover = harness.start_paused("removal", take_over(s), removal, "_take_over", when="after")
    sync = harness.start("sync", lambda: catalog_sync.sync(without(RETIRED)))
    # 'done' only if the sync finished on its own; 'blocked' if it waited for the open removal.
    assert harness.blocked_or_done(sync, rem) == "done", "the sync waited for the uncommitted removal"
    sync.result()
    assert not rem.done.is_set()  # the removal is still open, uncommitted
    assert not Permission.objects.get(code=RETIRED).is_active  # the retirement is committed
    after_takeover.open()
    assert rem.result().invitations_taken_over == (s["inv"].pk,)
    _accepting_the_taken_over_link_is_refused_as_retired(s)
    evidence("S4/R1: a sync arriving after the rehearsal committed before the removal; acceptance refused")


def _waited_xid(worker):
    """The transaction id ``worker`` is waiting for (an ungranted transactionid lock), or None."""
    rows = sql(
        "SELECT transactionid::text FROM pg_locks WHERE pid = %s AND locktype = 'transactionid' AND NOT granted",
        [worker.pid],
    )
    return rows[0][0] if rows else None


def _top_xid(worker):
    return sql("SELECT backend_xid::text FROM pg_stat_activity WHERE pid = %s", [worker.pid])[0][0]


def _poll(condition, what):
    deadline = time.monotonic() + WAIT
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting until {what}")
        time.sleep(0.01)  # pacing of the poll, not a correctness assumption


def test_s4_a_sync_waiting_during_the_rehearsal_stays_blocked_until_the_removal_commits(harness, stored):
    """
    A sync that starts waiting WHILE the rehearsal holds the share-lock waits first for the
    savepoint that took it. When that savepoint is released (still inside the rehearsal),
    PostgreSQL finds it committed into a transaction that is still running and moves the wait to
    the removal's TOP-LEVEL transaction; the rehearsal's later rollback does not wake it. So it
    stays blocked until the removal commits, and only then retires the permission.
    """
    s = stored
    after_takeover = harness.gate()
    harness.hook(removal, "_take_over", "removal", after=after_takeover.pause)
    rem, in_rehearsal = harness.start_paused("removal", take_over(s), access_services, "_lock_permissions")
    sync = harness.start("sync", lambda: catalog_sync.sync(without(RETIRED)))
    harness.wait_blocked(sync, rem)
    top = _top_xid(rem)
    _poll(lambda: _waited_xid(sync) is not None, "the sync waits for a transaction id")
    during = _waited_xid(sync)
    assert during != top  # during the rehearsal: the savepoint's own transaction id

    in_rehearsal.open()
    harness.wait_reached(after_takeover, rem)  # rehearsal over, removal still uncommitted
    _poll(lambda: _waited_xid(sync) == top, "the sync waits for the removal's top-level transaction")
    harness.wait_blocked(sync, rem)
    assert not sync.done.is_set() and Permission.objects.get(code=RETIRED).is_active

    after_takeover.open()
    assert rem.result().invitations_taken_over == (s["inv"].pk,)
    sync.result()  # only now could it go on
    assert not Permission.objects.get(code=RETIRED).is_active
    _accepting_the_taken_over_link_is_refused_as_retired(s)
    evidence(f"S4: sync waited on savepoint xid {during}, then on top-level xid {top} until the removal committed")


@pytest.mark.parametrize("first", ["sync", "removal"])
def test_s4_two_stored_codes_and_a_sync_never_deadlock(harness, svc, first):
    """Both sides lock permission rows in code order: no cycle, even with retry off."""
    send(svc, "admin2", "two@example.com", permissions=[
        {"code": "leads.view", "effect": "deny", "value": ""}, {"code": RETIRED, "effect": "grant", "value": ""},
    ])
    mail.outbox.clear()
    sync_call = lambda: catalog_sync.sync(without("ai.bot"))  # noqa: E731  (retires an unrelated code)
    if first == "sync":
        holder, waiter = other_first(harness, sync_call, take_over(svc))
        holder.result()
        taken = waiter.result()
    else:
        rem, gate = harness.start_paused("removal", take_over(svc), access_services, "_lock_permissions")
        sync = harness.start("sync", sync_call)
        harness.wait_blocked(sync, rem)
        gate.open()
        sync.result()
        taken = rem.result()
    assert len(taken.invitations_taken_over) == 1
    assert not Permission.objects.get(code="ai.bot").is_active
    assert len(invitation_emails("admin@example.com")) == 1
    evidence(f"S4 two codes, {first} first: no deadlock")


# --- S5: lock order, deadlock and whole-removal retry -------------------------------------------


def test_s5_the_removal_locks_company_first_and_holds_no_permission_lock_after_the_rehearsal(harness, stored):
    s = stored
    at = {name: harness.gate() for name in ("company", "before_takeover", "after_takeover")}
    looks = []

    def second_lookup():  # the re-check right after the company lock
        looks.append(1)
        if len(looks) == 2:
            at["company"].pause()

    harness.hook(removal, "removable_member", "removal", after=second_lookup)
    harness.hook(removal, "_take_over", "removal",
                 before=at["before_takeover"].pause, after=at["after_takeover"].pause)
    rem = harness.start("removal", take_over(s))
    permission = Permission.objects.get(code=RETIRED)

    harness.wait_reached(at["company"], rem)
    seen = {
        "company": locked(harness, "p1", Company, s["c1"].pk),
        "target": locked(harness, "p2", CompanyMembership, s["admin2"].pk),
        "invitation": locked(harness, "p3", Invitation, s["inv"].pk),
    }
    assert seen == {"company": True, "target": False, "invitation": False}
    at["company"].open()

    harness.wait_reached(at["before_takeover"], rem)
    seen = {
        "target": locked(harness, "p4", CompanyMembership, s["admin2"].pk),
        "actor": locked(harness, "p5", CompanyMembership, s["admin"].pk),
        "invitation": locked(harness, "p6", Invitation, s["inv"].pk),
        "permission": locked(harness, "p7", Permission, permission.pk),
    }
    assert seen == {"target": True, "actor": True, "invitation": False, "permission": False}
    at["before_takeover"].open()

    harness.wait_reached(at["after_takeover"], rem)
    seen = {
        "company": locked(harness, "p8", Company, s["c1"].pk),
        "invitation": locked(harness, "p9", Invitation, s["inv"].pk),
        "permission": locked(harness, "p10", Permission, permission.pk),
    }
    assert seen == {"company": True, "invitation": True, "permission": False}
    at["after_takeover"].open()
    assert rem.result().invitations_taken_over == (s["inv"].pk,)
    evidence("S5 lock order: company, then target and actor, then the invitation; no permission lock kept")


@pytest.fixture
def two(svc):
    first, second = send(svc, "admin2", "one@example.com"), send(svc, "admin2", "two@example.com")
    svc["first"], svc["second"] = first.invitation, second.invitation
    svc["originals"] = {i.pk: invitation_row(i) for i in (first.invitation, second.invitation)}
    mail.outbox.clear()
    return svc


def _deadlock_on_the_second_invitation(harness, s):
    """
    A wrong-order transaction holds the SECOND invitation, then asks for the company the removal
    holds. The removal has taken over the first invitation (its email queued) and waits for the
    second, so it waited first and PostgreSQL picks it as the deadlock victim.
    """
    call = take_over(s)
    other, gate = rogue(harness, (Invitation._meta.db_table, s["second"].pk), s["c1"].pk)
    service = harness.start("service", call)
    harness.wait_blocked(service, other)
    gate.open()
    return other, service


def test_s5_a_real_deadlock_reruns_the_whole_removal_and_no_email_of_the_failed_attempt_is_sent(
    harness, two, monkeypatch,
):
    s = two
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)
    attempts = attempts_of(harness, removal, "holdings")
    other, service = _deadlock_on_the_second_invitation(harness, s)
    other.result()
    taken = service.result()
    assert len(attempts) == 2  # the whole removal ran again from the top
    assert set(taken.invitations_taken_over) == {s["first"].pk, s["second"].pk}
    messages = invitation_emails("admin@example.com")
    assert len(messages) == 2 and all(live(token_of(m)) for m in messages)  # none from attempt 1
    assert removed_entries(s["admin2"]) == 1
    evidence("S5 real deadlock: removal retried whole, 2 attempts, 2 emails")


def test_s5_with_retry_off_the_deadlock_reaches_the_caller_and_nothing_changes(harness, two):
    s = two
    other, service = _deadlock_on_the_second_invitation(harness, s)
    other.result()
    assert sqlstate(service.failure()) == "40P01"
    assert fresh(s["admin2"]).status == "active" and removed_entries(s["admin2"]) == 0
    assert {pk: invitation_row(pk) for pk in s["originals"]} == s["originals"]
    assert invitation_emails() == []
    evidence("S5 retry off: 40P01 to the caller, nothing changed, no email")
