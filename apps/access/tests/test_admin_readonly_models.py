"""Permission, MembershipPermission and AccessChangeLog are view-only in the admin."""

import pytest
from django.contrib.admin.sites import site
from django.test import RequestFactory
from django.urls import reverse

from apps.access.admin import AccessChangeLogAdmin, MembershipPermissionAdmin, PermissionAdmin
from apps.access.models import AccessChangeLog, MembershipPermission, Permission

from .admin_support import post_change

pytestmark = pytest.mark.django_db

MODELS = [Permission, MembershipPermission, AccessChangeLog]


def name(model, kind):
    return f"admin:access_{model._meta.model_name}_{kind}"


@pytest.fixture
def populated(op_client, svc):
    post_change(op_client, svc["user"], access_level="read_only")  # one AccessChangeLog row
    return svc


def test_registered_with_the_read_only_admins():
    assert isinstance(site._registry[Permission], PermissionAdmin)
    assert isinstance(site._registry[MembershipPermission], MembershipPermissionAdmin)
    assert isinstance(site._registry[AccessChangeLog], AccessChangeLogAdmin)


@pytest.mark.parametrize("model", MODELS)
def test_no_add_change_delete_for_a_superuser(model, operator):
    model_admin = site._registry[model]
    request = RequestFactory().get("/x/")
    request.user = operator
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)
    assert model_admin.get_actions(request) == {}
    assert model_admin.save_as is False


@pytest.mark.parametrize("model", MODELS)
def test_changelist_and_detail_render(model, op_client, populated):
    assert op_client.get(reverse(name(model, "changelist"))).status_code == 200
    obj = model.objects.first()
    assert obj is not None
    assert op_client.get(reverse(name(model, "change"), args=[obj.pk])).status_code == 200


@pytest.mark.parametrize("model", MODELS)
def test_add_change_delete_urls_are_forbidden(model, op_client, populated):
    obj = model.objects.first()
    assert op_client.get(reverse(name(model, "add"))).status_code == 403
    assert op_client.post(reverse(name(model, "add")), {}).status_code == 403
    assert op_client.post(reverse(name(model, "change"), args=[obj.pk]), {"code": "x"}).status_code == 403
    assert op_client.post(reverse(name(model, "delete"), args=[obj.pk]), {"post": "yes"}).status_code == 403
    assert model.objects.filter(pk=obj.pk).exists()


@pytest.mark.parametrize("model", MODELS)
def test_changelist_actions_cannot_delete(model, op_client, populated):
    before = model.objects.count()
    pks = [str(p) for p in model.objects.values_list("pk", flat=True)]
    op_client.post(
        reverse(name(model, "changelist")),
        {"action": "delete_selected", "_selected_action": pks, "post": "yes"},
    )
    assert model.objects.count() == before


def test_the_audit_row_shows_identity_in_the_list(op_client, populated):
    r = op_client.get(reverse(name(AccessChangeLog, "changelist")))
    assert b"django_admin" in r.content or b"Django admin" in r.content
