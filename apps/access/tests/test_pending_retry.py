"""The activation check and the approval run again, whole, after a deadlock."""

import pytest
from django.db import OperationalError

from apps.access import services
from apps.access.actors import Actor
from apps.access.models import AccessChangeLog
from apps.access.services import OverrideSpec, set_permission_override

from .test_services_retry import fail_after, no_waiting  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

SYSTEM = Actor.system()


@pytest.fixture
def pending(svc):
    member = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    set_permission_override(Actor.api(svc["admin"]), member, OverrideSpec("leads.delete", "grant"))
    return member


def test_activation_is_checked_again_on_each_attempt(svc, pending, monkeypatch):
    checks = fail_after(monkeypatch, services, "_assert_pending_access_authorized", 0)
    logged = fail_after(monkeypatch, services, "_log", 2)
    result = services.set_membership_status(Actor.api(svc["admin"]), pending, "active")
    assert result.changed and len(checks) == 3 and len(logged) == 3
    assert AccessChangeLog.objects.filter(target=pending, kind="status").count() == 1


def test_approval_succeeds_after_deadlocks_with_one_set_of_audit_rows(svc, pending, monkeypatch):
    logged = fail_after(monkeypatch, services, "_log", 2)
    result = services.approve_pending_access(
            Actor.api(svc["admin"]), pending, services.pending_access_version(pending)
        )
    assert len(result.log_entries) == 2 and len(logged) == 4  # 2 failed first writes + 2 entries
    assert AccessChangeLog.objects.filter(target=pending, kind="approved").count() == 2


def test_approval_gives_up_after_three_and_changes_nothing(svc, pending, monkeypatch):
    fail_after(monkeypatch, services, "_log", 99)
    before = AccessChangeLog.objects.count()
    with pytest.raises(OperationalError):
        services.approve_pending_access(
            Actor.api(svc["admin"]), pending, services.pending_access_version(pending)
        )
    assert AccessChangeLog.objects.count() == before
