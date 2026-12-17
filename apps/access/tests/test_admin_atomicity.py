"""
A change-form POST is all-or-nothing: both membership changes, their
AccessChangeLog rows and the inline job-role changes succeed together or not at
all, a failure is a normal form error (never a 500), and Django's LogEntry is
only written for a submission that really succeeded.
"""

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.admin.sites import site
from django.contrib.messages import get_messages
from django.test import RequestFactory

from apps.access.admin_forms import AdminSaveRejected
from apps.access.exceptions import AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.accounts.models import CompanyMembership, MembershipJobRole

from .admin_support import form_errors, post_change

pytestmark = pytest.mark.django_db


@pytest.fixture
def pending(svc):
    """A pending User in company c1: promote + activate is a two-service change."""
    return svc["member"](svc["c1"], "pending@example.com", "user", status="pending")


def snapshot(m):
    return {
        "row": CompanyMembership.objects.filter(pk=m.pk)
        .values("access_level", "status", "joined_at")
        .get(),
        "access_log": AccessChangeLog.objects.count(),
        "admin_log": LogEntry.objects.count(),
        "assignments": MembershipJobRole.objects.count(),
        "overrides": MembershipPermission.objects.count(),
    }


def assert_failed_cleanly(response, before, m, code):
    assert response.status_code == 200  # a normal re-rendered form, not a 500
    errors = form_errors(response)
    assert any(code in e for e in errors), errors
    assert snapshot(m) == before  # nothing written anywhere
    msgs = [str(x) for x in get_messages(response.wsgi_request)]
    assert not any("successfully" in x for x in msgs)  # no success recorded


# --- the first service call fails ------------------------------------------------


def test_first_call_fails(op_client, pending, injector):
    before = snapshot(pending)
    injector.fail_on(3, AccessValidationError("boom_first", "first failed"))  # 1-2 = dry run
    r = post_change(op_client, pending, access_level="admin", status="active")
    assert injector.calls == 3  # the second real call never ran
    assert_failed_cleanly(r, before, pending, "boom_first")


# --- the second call fails after the first succeeded -----------------------------


def test_second_call_fails_and_first_is_rolled_back_with_its_audit_row(
    op_client, pending, injector
):
    before = snapshot(pending)
    injector.fail_on(4, AccessValidationError("boom_second", "second failed"))
    r = post_change(op_client, pending, access_level="admin", status="active")
    assert injector.calls == 4  # call 3 (level) succeeded, call 4 (status) failed
    assert_failed_cleanly(r, before, pending, "boom_second")
    pending.refresh_from_db()
    assert pending.access_level == "user" and pending.status == "pending"
    assert pending.joined_at is None
    assert not AccessChangeLog.objects.filter(target=pending).exists()


def test_removed_to_active_goes_status_first_and_rolls_back_when_level_fails(
    op_client, svc, injector
):
    removed = svc["member"](svc["c1"], "gone@example.com", "user", status="removed")
    before = snapshot(removed)
    injector.fail_on(4, AccessValidationError("boom_level", "level failed"))
    r = post_change(op_client, removed, access_level="admin", status="active")
    assert_failed_cleanly(r, before, removed, "boom_level")
    removed.refresh_from_db()
    assert removed.status == "removed"  # the successful status call was undone


# --- inline job-role failure after the membership changes ------------------------


def test_inline_failure_rolls_back_the_membership_changes_too(
    op_client, pending, roles, monkeypatch
):
    def boom(membership, role):
        raise AccessValidationError("inline_boom", "role refused")

    monkeypatch.setattr("apps.accounts.admin.assign_job_role", boom)
    before = snapshot(pending)
    r = post_change(
        op_client, pending, access_level="admin", status="active", new_roles=[roles["a_sales"]]
    )
    assert_failed_cleanly(r, before, pending, "inline_boom")


# --- natural failures are caught by the dry run (never reach save_model) ---------


def test_rule_violation_is_a_form_error_from_the_dry_run(op_client, world, injector):
    only_admin = world["admin"]
    before = snapshot(only_admin)
    r = post_change(op_client, only_admin, access_level="user")
    assert injector.calls == 1  # only the dry run ran the service
    assert_failed_cleanly(r, before, only_admin, "last_admin")


# --- bugs are not disguised as form errors ---------------------------------------


def test_unexpected_exception_is_not_swallowed_and_still_rolls_back(
    op_client, pending, injector
):
    before = snapshot(pending)
    injector.fail_on(4, RuntimeError("real bug"))
    with pytest.raises(RuntimeError):
        post_change(op_client, pending, access_level="admin", status="active")
    assert snapshot(pending) == before  # call 3 was undone as well


# --- the second rendering pass cannot loop ---------------------------------------


def test_a_second_rejection_is_raised_not_retried(monkeypatch, operator):
    from django.contrib.admin import ModelAdmin

    calls = []

    def always_rejects(self, *a, **k):
        calls.append(1)
        raise AdminSaveRejected("x", "y")

    monkeypatch.setattr(ModelAdmin, "changeform_view", always_rejects)
    model_admin = site._registry[CompanyMembership]
    request = RequestFactory().post("/x/")
    request.user = operator
    with pytest.raises(AdminSaveRejected):
        model_admin.changeform_view(request, "pk")
    assert len(calls) == 2  # original + exactly one re-render


def test_admin_save_rejected_is_not_a_validation_error():
    from django.core.exceptions import PermissionDenied, ValidationError

    assert not issubclass(AdminSaveRejected, (ValidationError, PermissionDenied))


# --- success still produces every record -----------------------------------------


def test_successful_two_field_change_writes_both_audit_rows_and_one_admin_log(
    op_client, operator, pending
):
    r = post_change(op_client, pending, access_level="admin", status="active")
    assert r.status_code == 302
    pending.refresh_from_db()
    assert (pending.access_level, pending.status) == ("admin", "active")
    assert pending.joined_at is not None

    rows = list(AccessChangeLog.objects.filter(target=pending).order_by("created_at", "kind"))
    assert {(x.kind, x.old_value, x.new_value) for x in rows} == {
        ("access_level", "user", "admin"),
        ("status", "pending", "active"),
    }
    assert all(x.source == "django_admin" and x.operator_id == operator.pk for x in rows)
    assert all(x.actor_id is None for x in rows)  # operator holds no membership here

    entries = LogEntry.objects.filter(object_id=str(pending.pk))
    assert entries.count() == 1
    text = entries.get().get_change_message().lower()
    assert "status" in text and "access level" in text
    msgs = [str(x) for x in get_messages(r.wsgi_request)]
    assert any("successfully" in x for x in msgs)


def test_removed_to_active_with_level_change_succeeds_status_first(op_client, svc):
    removed = svc["member"](svc["c1"], "gone2@example.com", "user", status="removed")
    r = post_change(op_client, removed, access_level="read_only", status="active")
    assert r.status_code == 302
    removed.refresh_from_db()
    assert (removed.access_level, removed.status) == ("read_only", "active")
    kinds = list(
        AccessChangeLog.objects.filter(target=removed).order_by("created_at").values_list("kind", flat=True)
    )
    assert kinds == ["status", "access_level"]


def test_a_failed_attempt_then_a_good_one_leaves_exactly_the_good_records(
    op_client, pending, injector
):
    injector.fail_on(4, AccessValidationError("boom", "x"))
    post_change(op_client, pending, access_level="admin", status="active")
    injector.plan.clear()
    r = post_change(op_client, pending, access_level="admin", status="active")
    assert r.status_code == 302
    assert AccessChangeLog.objects.filter(target=pending).count() == 2
    assert LogEntry.objects.filter(object_id=str(pending.pk)).count() == 1
