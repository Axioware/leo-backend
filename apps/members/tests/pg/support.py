"""
Shared pieces of the Stage 11.3 PostgreSQL race tests (member removal, Phase 4).

Every race makes two transactions really overlap: one is stopped at a Gate while it holds its
locks, uncommitted, and the test waits until PostgreSQL itself (pg_blocking_pids) reports the
other one blocked by it. Nothing relies on sleeping. Each worker runs on its own connection,
verified against the test database before it does anything (apps.access.tests.pg.concurrency).
"""

import re

from django.core import mail
from django.db import OperationalError, transaction

from apps.access.actors import Actor
from apps.access.exceptions import AccessValidationError
from apps.access.tests.pg.concurrency import sql, sqlstate
from apps.accounts.models import CompanyMembership
from apps.invitations import services as invitation_services
from apps.invitations.models import Invitation
from apps.members import removal

SYSTEM = Actor.system()
PASSWORD = "Sufficiently-long-9x"
LOCK_NOT_AVAILABLE = "55P03"


# --- calls ------------------------------------------------------------------------------------


def fresh(member):
    return CompanyMembership.objects.get(pk=member.pk)


def expected_version(s, name):
    """The version a preview would show right now (read in the test thread, before any race)."""
    target = fresh(s[name])
    return removal.removal_version(target, removal.holdings(target))


def remove(s, target, *, expected, who="admin", handover="revoke"):
    """``remove_member`` as the API calls it, to run in a worker."""
    return lambda: removal.remove_member(
        Actor.api(s[who]), s["c1"].pk, s[target].pk, expected_version=expected, sent_invitations=handover,
    )


def send(s, inviter, email, **kwargs):
    return invitation_services.create_invitation(Actor.api(s[inviter]), s["c1"].pk, email, **kwargs)


def code(error):
    return getattr(error, "code", None)


# --- races ------------------------------------------------------------------------------------


def hold(harness, name, call):
    """
    Run ``call`` inside a transaction that then stops, uncommitted, still holding every lock
    ``call`` took (the services' own transactions become savepoints of it).
    """
    gate = harness.gate()

    def run():
        with transaction.atomic():
            value = call()
            gate.pause()
        return value

    worker = harness.start(name, run)
    harness.wait_reached(gate, worker)
    return worker, gate


def other_first(harness, holder_call, waiter_call, *, inspect=None):
    """
    ``holder_call`` runs first and stops holding its locks; ``waiter_call`` must block on it
    (PostgreSQL says so); ``inspect(waiter)`` runs while it is blocked; then the holder commits.
    """
    holder, gate = hold(harness, "holder", holder_call)
    waiter = harness.start("waiter", waiter_call)
    harness.wait_blocked(waiter, holder)
    if inspect:
        inspect(waiter)
    gate.open()
    return holder, waiter


def removal_first(harness, removal_call, other_call, *, pause=(removal, "_take_over")):
    """
    The removal runs first and stops right after ``pause`` (default: after a takeover), its
    transaction open; ``other_call`` must block on it; then the removal commits.
    """
    module, func = pause
    first, gate = harness.start_paused("removal", removal_call, module, func, when="after")
    other = harness.start("other", other_call)
    harness.wait_blocked(other, first)
    gate.open()
    return first, other


def locked(harness, label, model, pk):
    """
    True if another transaction holds a lock on the row that conflicts with FOR UPDATE.
    Probed with NOWAIT from a fresh, verified connection, rolled back at once.
    """

    def run():
        try:
            with transaction.atomic():
                sql(f"SELECT 1 FROM {model._meta.db_table} WHERE id = %s FOR UPDATE NOWAIT", [pk])
            return False
        except OperationalError as exc:
            if sqlstate(exc) == LOCK_NOT_AVAILABLE:
                return True
            raise

    return harness.start(label, run).result()


# --- links and email ---------------------------------------------------------------------------


def invitation_emails(sender_email=None):
    """The invitation emails in the outbox, oldest first, optionally only those from ``sender_email``."""
    messages = [m for m in mail.outbox if "invited you to join" in m.body]
    if sender_email is not None:
        messages = [m for m in messages if m.body.startswith(f"{sender_email} invited you")]
    return messages


def token_of(message):
    return re.search(r"token=([A-Za-z0-9_-]+)", message.body).group(1)


def live(token):
    """Does this raw link still open a usable invitation?"""
    try:
        invitation_services.preview_invitation(token)
    except AccessValidationError:
        return False
    return True


def invitation_row(invitation):
    pk = getattr(invitation, "pk", invitation)
    return Invitation.objects.values(
        "state", "invited_by_id", "token_digest", "email_token_digest", "expires_at", "revoked_by_id",
    ).get(pk=pk)
