"""Actor identity of admin changes: the services decide, the admin only passes the user."""

import pytest
from django.contrib.auth.models import Permission as DjangoPermission

from apps.access.models import AccessChangeLog
from apps.accounts.models import User

from .admin_support import change_url, form_errors, post_change

pytestmark = pytest.mark.django_db


def staff(email, *codenames, operate=False):
    user = User.objects.create_user(email=email, password="pw-12345!x", is_staff=True)
    perms = list(DjangoPermission.objects.filter(codename__in=codenames))
    if operate:
        perms.append(DjangoPermission.objects.get(codename="operate_company_access"))
    user.user_permissions.set(perms)
    return user


def test_operator_without_membership_is_recorded_as_operator(op_client, operator, svc):
    post_change(op_client, svc["user"], access_level="read_only")
    log = AccessChangeLog.objects.get()
    assert (log.source, log.actor_id, log.operator_id) == ("django_admin", None, operator.pk)


def test_operator_with_active_membership_is_recorded_as_that_membership(client, svc):
    user = User.objects.create_superuser(email="boss@example.com", password="pw-12345!x")
    from apps.accounts.models import CompanyMembership

    mine = CompanyMembership.objects.create(
        company=svc["c1"], user=user, status="active", access_level="user"
    )
    client.force_login(user)
    post_change(client, svc["ro"], access_level="user")
    log = AccessChangeLog.objects.get()
    assert (log.source, log.actor_id, log.operator_id) == ("django_admin", mine.pk, None)


def test_staff_with_operator_permission_may_change(client, svc):
    user = staff("op@example.com", "change_companymembership", "view_companymembership", operate=True)
    client.force_login(user)
    assert post_change(client, svc["user"], access_level="read_only").status_code == 302
    assert AccessChangeLog.objects.get().operator_id == user.pk


def test_staff_without_operator_permission_cannot_edit_access(client, svc):
    user = staff("nope@example.com", "change_companymembership", "view_companymembership")
    client.force_login(user)
    page = client.get(change_url(svc["user"]))
    assert page.status_code == 200
    fields = page.context["adminform"].form.fields
    assert "status" not in fields and "access_level" not in fields
    r = post_change(client, svc["user"], status="removed", access_level="read_only")
    assert r.status_code in (200, 302)
    svc["user"].refresh_from_db()
    assert (svc["user"].status, svc["user"].access_level) == ("active", "user")
    assert not AccessChangeLog.objects.exists()


def test_user_without_model_permission_is_refused(client, svc):
    user = staff("view@example.com", "view_companymembership", operate=True)
    client.force_login(user)
    assert post_change(client, svc["user"], status="removed").status_code == 403
    svc["user"].refresh_from_db()
    assert svc["user"].status == "active"


def test_non_staff_user_cannot_reach_the_admin(client, svc):
    client.force_login(svc["user"].user)
    assert post_change(client, svc["ro"], status="removed").status_code in (302, 403)
    svc["ro"].refresh_from_db()
    assert svc["ro"].status == "active"


def test_audit_rows_exist_for_every_admin_change(op_client, svc):
    p = svc["member"](svc["c1"], "p@example.com", "user", status="pending")
    post_change(op_client, p, access_level="read_only", status="active")
    p.refresh_from_db()  # post_change re-posts the instance's current values
    post_change(op_client, p, status="removed")
    kinds = list(AccessChangeLog.objects.filter(target=p).order_by("created_at").values_list("kind", "new_value"))
    assert kinds == [("access_level", "read_only"), ("status", "active"), ("status", "removed")]


def test_dry_run_leaves_nothing_behind(op_client, world):
    r = post_change(op_client, world["admin"], access_level="user")  # refused by last_admin
    assert any("last_admin" in e for e in form_errors(r))
    assert not AccessChangeLog.objects.exists()
