"""A membership created in the admin can only start as pending/user, joined_at NULL."""

import pytest
from django.contrib.admin.sites import site
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory

from apps.access.models import AccessChangeLog
from apps.accounts.models import CompanyMembership, User

from .admin_support import add_url

pytestmark = pytest.mark.django_db


@pytest.fixture
def newcomer(db):
    return User.objects.create_user(email="new@example.com", password="pw-12345!x")


def test_add_form_has_only_company_and_user(op_client):
    r = op_client.get(add_url())
    assert r.status_code == 200
    assert list(r.context["adminform"].form.fields) == ["company", "user"]


def test_created_membership_is_pending_user_without_joined_at(op_client, world, newcomer):
    r = op_client.post(add_url(), {"company": world["c1"].pk, "user": newcomer.pk})
    assert r.status_code == 302
    m = CompanyMembership.objects.get(user=newcomer)
    assert (m.status, m.access_level, m.joined_at) == ("pending", "user", None)
    # Nothing is granted or changed: the only entry records the starting level.
    (entry,) = AccessChangeLog.objects.filter(target=m)
    assert (entry.kind, entry.old_value, entry.new_value, entry.sequence) == ("created", "", "user", 1)


def test_tampered_post_cannot_create_active_or_admin(op_client, world, newcomer):
    r = op_client.post(
        add_url(),
        {
            "company": world["c1"].pk, "user": newcomer.pk,
            "status": "active", "access_level": "admin",
            "joined_at_0": "2020-01-01", "joined_at_1": "00:00:00",
        },
    )
    assert r.status_code == 302
    m = CompanyMembership.objects.get(user=newcomer)
    assert (m.status, m.access_level, m.joined_at) == ("pending", "user", None)


def test_prefill_through_get_parameters_is_ignored(op_client, world, newcomer):
    r = op_client.get(add_url() + "?status=active&access_level=admin")
    assert r.status_code == 200
    assert "status" not in r.context["adminform"].form.fields
    op_client.post(
        add_url() + "?status=active&access_level=admin",
        {"company": world["c1"].pk, "user": newcomer.pk},
    )
    m = CompanyMembership.objects.get(user=newcomer)
    assert (m.status, m.access_level) == ("pending", "user")


def test_duplicate_company_user_pair_is_a_form_error(op_client, world):
    r = op_client.post(add_url(), {"company": world["c1"].pk, "user": world["user"].user_id})
    assert r.status_code == 200
    assert r.context["adminform"].form.errors


def test_save_model_refuses_to_create_anything_else(world, newcomer, operator):
    """Defense in depth: if a field is ever added to the add form, creation fails loudly."""
    model_admin = site._registry[CompanyMembership]
    request = RequestFactory().post("/x/")
    request.user = operator
    for kwargs in ({"status": "active"}, {"access_level": "admin"}, {"joined_at": "2020-01-01T00:00:00Z"}):
        obj = CompanyMembership(company=world["c1"], user=newcomer, **kwargs)
        with pytest.raises(ImproperlyConfigured):
            model_admin.save_model(request, obj, None, False)
    assert not CompanyMembership.objects.filter(user=newcomer).exists()


def test_save_as_is_off_and_the_add_page_has_no_inlines(operator, world):
    model_admin = site._registry[CompanyMembership]
    assert model_admin.save_as is False
    request = RequestFactory().get("/x/")
    request.user = operator
    assert model_admin.get_inline_instances(request, None) == []
    for inline in model_admin.get_inline_instances(request, world["user"]):
        assert inline.has_add_permission(request, None) is False
