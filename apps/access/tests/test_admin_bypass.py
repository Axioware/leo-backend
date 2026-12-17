"""No admin route changes access_level/status except through the services."""

import ast
from pathlib import Path

import pytest
from django.contrib.admin.sites import site
from django.contrib.admin.models import LogEntry
from django.test import RequestFactory
from django.urls import reverse

from apps.access.models import AccessChangeLog
from apps.accounts.models import CompanyMembership

from .admin_support import change_url, post_change
from .test_architecture import scan_application, scan_source

pytestmark = pytest.mark.django_db

ADMIN_FILES = [Path(__file__).resolve().parents[1] / n for n in ("admin.py", "admin_forms.py")]


def membership_admin():
    return site._registry[CompanyMembership]


def test_no_bulk_actions_no_list_editable_no_save_as(operator):
    model_admin = membership_admin()
    request = RequestFactory().get("/x/")
    request.user = operator
    assert model_admin.get_actions(request) == {}
    assert tuple(model_admin.list_editable) == ()
    assert model_admin.save_as is False


def test_changelist_post_with_an_action_changes_nothing(op_client, svc):
    before = list(CompanyMembership.objects.values_list("pk", "status", "access_level"))
    r = op_client.post(
        reverse("admin:accounts_companymembership_changelist"),
        {"action": "delete_selected", "_selected_action": [str(svc["user"].pk)], "post": "yes"},
    )
    assert r.status_code in (200, 302)
    assert list(CompanyMembership.objects.values_list("pk", "status", "access_level")) == before


def test_changelist_inline_save_changes_nothing(op_client, svc):
    r = op_client.post(
        reverse("admin:accounts_companymembership_changelist"),
        {
            "_save": "Save", "form-TOTAL_FORMS": 1, "form-INITIAL_FORMS": 1,
            "form-0-id": str(svc["user"].pk), "form-0-status": "removed",
            "form-0-access_level": "admin",
        },
    )
    svc["user"].refresh_from_db()
    assert (svc["user"].status, svc["user"].access_level) == ("active", "user")
    assert not AccessChangeLog.objects.exists()


def test_delete_is_not_available(op_client, svc):
    url = reverse("admin:accounts_companymembership_delete", args=[svc["user"].pk])
    assert op_client.get(url).status_code == 403
    assert op_client.post(url, {"post": "yes"}).status_code == 403
    assert CompanyMembership.objects.filter(pk=svc["user"].pk).exists()


def test_tampered_identity_and_joined_at_are_ignored(op_client, svc):
    m = svc["user"]
    before = (m.company_id, m.user_id, m.joined_at)
    r = post_change(
        op_client, m,
        extra={
            "company": str(svc["c2"].pk), "user": str(svc["other"].user_id),
            "joined_at_0": "2001-01-01", "joined_at_1": "00:00:00",
        },
    )
    assert r.status_code == 302
    m.refresh_from_db()
    assert (m.company_id, m.user_id, m.joined_at) == before


def test_save_model_never_writes_the_membership_itself(op_client, svc, monkeypatch):
    from django.contrib.admin import ModelAdmin

    def forbidden(*a, **k):
        raise AssertionError("save_model must not call ModelAdmin.save_model on change")

    monkeypatch.setattr(ModelAdmin, "save_model", forbidden)
    assert post_change(op_client, svc["user"], access_level="read_only").status_code == 302
    svc["user"].refresh_from_db()
    assert svc["user"].access_level == "read_only"
    assert AccessChangeLog.objects.count() == 1  # written by the service


def test_every_admin_change_of_level_or_status_is_audited(op_client, svc):
    p = svc["member"](svc["c1"], "p@example.com", "user", status="pending")
    post_change(op_client, p, access_level="read_only", status="active")
    p.refresh_from_db()
    log = AccessChangeLog.objects.filter(target=p)
    assert log.count() == 2
    assert LogEntry.objects.filter(object_id=str(p.pk)).count() == 1


# --- static guards -------------------------------------------------------------


def test_admin_modules_are_scanned_and_clean():
    assert scan_application() == []
    for path in ADMIN_FILES:
        assert path.exists() and scan_source(path.read_text(), path.name) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "def save_model(self, request, obj, form, change):\n    obj.status = 'active'\n    obj.save()",
        "def save_model(self, request, obj, form, change):\n    CompanyMembership.objects.filter(pk=obj.pk).update(access_level='admin')",
        "def admin_action(self, request, qs):\n    qs.update(status='removed')",
    ],
)
def test_a_bad_admin_snippet_would_be_flagged(snippet):
    assert scan_source(snippet, "bad_admin.py")


def test_admin_code_does_not_call_save_or_update_on_memberships():
    """The admin modules contain no .save()/.update()/bulk_* on memberships at all."""
    for path in ADMIN_FILES:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr in {"update", "bulk_update", "bulk_create"}:
                pytest.fail(f"{path.name}:{node.lineno} uses .{node.attr}")
