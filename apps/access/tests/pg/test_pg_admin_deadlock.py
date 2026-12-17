"""
Stage 7.3 fix, step 4B (D5): a REAL deadlock during a Django-admin save becomes a
form error. The admin request runs on its own connection in a worker; another
transaction locks in the wrong order. Service retry is left ON, as in
production, to show that the admin still does not retry.
"""

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.db import OperationalError, transaction

from apps.access import admin as access_admin
from apps.access import admin_forms, services
from apps.access.models import AccessChangeLog
from apps.accounts.models import CompanyMembership, MembershipJobRole
from apps.common import retry

from ..admin_support import change_url, form_errors, post_change
from .concurrency import baseline, check_invariants, evidence, sql, sqlstate

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

MESSAGE = (
    "Another operation conflicted with this change. Nothing was saved. Please try again."
)


@pytest.fixture(autouse=True)
def retry_on(_deadlock_retry_off, monkeypatch):
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 3)


def rogue(harness, table, pk, company_id):
    """Lock one row; once released, lock the company (the wrong order)."""
    gate = harness.gate()

    def run():
        with transaction.atomic():
            sql(f"SELECT 1 FROM {table} WHERE id = %s FOR UPDATE", [pk])
            gate.pause()
            sql("SELECT 1 FROM accounts_company WHERE id = %s FOR UPDATE", [company_id])

    worker = harness.start("rogue", run)
    harness.wait_reached(gate, worker)
    return worker, gate


class Counts:
    def __init__(self, harness):
        self.dry_runs = self.saves = self.responses = 0
        self.save_gate = None
        harness.hook(admin_forms, "dry_run", "admin", before=self._dry_run)
        harness.hook(access_admin, "apply_steps", "admin", before=self._save)
        harness.hook(access_admin.CompanyMembershipAdmin, "response_change", "admin",
                     after=self._response)

    def _dry_run(self):
        self.dry_runs += 1

    def _save(self):
        self.saves += 1
        if self.save_gate:
            self.save_gate.pause()

    def _response(self):
        self.responses += 1


def messages_of(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


def untouched(member, start, log_entries):
    member.refresh_from_db()
    assert (member.status, member.access_level) == ("active", "user")
    assert not MembershipJobRole.objects.exists()
    assert LogEntry.objects.count() == log_entries
    check_invariants(start, [])


# phase: (what is posted, expected dry runs, expected save calls)
PHASES = {
    "dry_run": ({"status": "removed", "access_level": "read_only"}, 1, 0),
    "save": ({"status": "removed", "access_level": "read_only"}, 1, 1),
    "commit": ({"status": "removed", "access_level": "read_only"}, 1, 1),
    "job_role_inline": ({"new_roles": "a_sales"}, 0, 1),
}


@pytest.mark.parametrize("phase", PHASES)
def test_a_real_deadlock_is_shown_as_a_form_error(harness, roles, svc, op_client, operator, phase):
    posted, dry_runs, saves = PHASES[phase]
    posted = dict(posted)
    if "new_roles" in posted:
        posted["new_roles"] = [roles[posted["new_roles"]]]
    member = svc["user"]
    start, log_entries = baseline(), LogEntry.objects.count()
    counts = Counts(harness)
    if phase == "save":
        counts.save_gate = harness.gate()

    # What the other transaction holds. At "commit" it is the operator's user
    # row, which only COMMIT touches (deferred foreign keys of the audit rows).
    held = (
        ("accounts_user", operator.pk) if phase == "commit"
        else ("accounts_companymembership", member.pk)
    )

    def post():
        return post_change(op_client, member, **posted)

    if phase == "save":  # let the dry run pass, then take the row
        request = harness.start("admin", post)
        harness.wait_reached(counts.save_gate, request)
        other, gate = rogue(harness, *held, svc["c1"].pk)
        counts.save_gate.open()
    else:
        other, gate = rogue(harness, *held, svc["c1"].pk)
        request = harness.start("admin", post)
    harness.wait_blocked(request, by=other)
    waiting = harness.waiting_query(request)
    assert (waiting == "COMMIT") is (phase == "commit")
    gate.open()
    other.result()
    response = request.result()

    assert response.status_code == 200
    assert form_errors(response) == [MESSAGE]
    assert MESSAGE in response.content.decode()
    assert messages_of(response) == []
    assert "successfully" not in response.content.decode()
    # No automatic retry: one attempt, and the second pass neither dry-runs nor saves.
    assert (counts.dry_runs, counts.saves) == (dry_runs, saves)
    assert counts.responses == (1 if phase == "commit" else 0)
    untouched(member, start, log_entries)

    # Nothing is left over for the next page either.
    page = op_client.get(change_url(member))
    assert page.status_code == 200 and messages_of(page) == []

    # The same submission by hand now goes through.
    again = post_change(op_client, member, **posted)
    assert again.status_code == 302
    assert any("successfully" in m for m in messages_of(op_client.get(again.url)))
    member.refresh_from_db()
    if phase == "job_role_inline":
        assert MembershipJobRole.objects.count() == 1
    else:
        assert (member.status, member.access_level) == ("removed", "read_only")
        assert AccessChangeLog.objects.exclude(pk__in=start["log_ids"]).count() == 2
    assert LogEntry.objects.count() == log_entries + 1
    evidence(f"admin deadlock at {phase}: waiting={waiting.split()[0]} HTTP 200, "
             f"dry_runs={dry_runs} saves={saves}")


@pytest.mark.parametrize("code", ["55P03", "57014", "40001", "XX000"])
def test_other_database_errors_are_not_reported_as_a_conflict(harness, svc, op_client, code):
    member = svc["user"]
    start, log_entries = baseline(), LogEntry.objects.count()
    calls = []

    def raise_it():
        calls.append(1)
        sql(f"DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '{code}'; END $$")

    harness.hook(access_admin, "apply_steps", "admin", after=raise_it)
    error = harness.start(
        "admin", lambda: post_change(op_client, member, access_level="read_only")
    ).failure()
    assert isinstance(error, Exception) and sqlstate(error) == code
    if code != "XX000":
        assert isinstance(error, OperationalError)
    assert calls == [1]
    untouched(member, start, log_entries)


def test_a_real_deadlock_is_not_caught_when_the_caller_owns_the_transaction(
    harness, svc, op_client
):
    member = svc["user"]
    start, log_entries = baseline(), LogEntry.objects.count()
    other, gate = rogue(harness, "accounts_companymembership", member.pk, svc["c1"].pk)

    def post():
        with transaction.atomic():
            post_change(op_client, member, access_level="read_only")

    request = harness.start("admin", post)
    harness.wait_blocked(request, by=other)
    gate.open()
    other.result()
    assert sqlstate(request.failure()) == "40P01"
    untouched(member, start, log_entries)
