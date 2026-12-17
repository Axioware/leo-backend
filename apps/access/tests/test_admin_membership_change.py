"""Level/status changes in the admin go through the Stage 3 services and keep their rules."""

import pytest

from apps.access.models import AccessChangeLog, MembershipPermission
from apps.accounts.services import assign_job_role

from .admin_support import form_errors, post_change

pytestmark = pytest.mark.django_db


def refused(r, code):
    assert r.status_code == 200
    assert any(code in e for e in form_errors(r)), form_errors(r)


def test_activation_sets_joined_at_once_and_reactivation_keeps_it(op_client, svc):
    m = svc["member"](svc["c1"], "p@example.com", "user", status="pending")
    assert post_change(op_client, m, status="active").status_code == 302
    m.refresh_from_db()
    first = m.joined_at
    assert first is not None
    assert post_change(op_client, m, status="removed").status_code == 302
    assert post_change(op_client, m, status="active").status_code == 302
    m.refresh_from_db()
    assert m.joined_at == first


def test_invalid_transition_is_refused(op_client, svc):
    m = svc["member"](svc["c1"], "gone@example.com", "user", status="removed")
    refused(post_change(op_client, m, status="pending"), "invalid_transition")
    m.refresh_from_db()
    assert m.status == "removed"


def test_level_change_on_removed_membership_is_refused(op_client, svc):
    m = svc["member"](svc["c1"], "gone@example.com", "user", status="removed")
    refused(post_change(op_client, m, access_level="read_only"), "target_removed")


def test_level_change_for_pending_and_active(op_client, svc):
    pending = svc["member"](svc["c1"], "p@example.com", "user", status="pending")
    assert post_change(op_client, pending, access_level="read_only").status_code == 302
    assert post_change(op_client, svc["user"], access_level="read_only").status_code == 302
    pending.refresh_from_db(); svc["user"].refresh_from_db()
    assert pending.access_level == svc["user"].access_level == "read_only"


def test_last_active_admin_cannot_be_demoted_or_removed(op_client, world):
    refused(post_change(op_client, world["admin"], access_level="user"), "last_admin")
    refused(post_change(op_client, world["admin"], status="removed"), "last_admin")
    world["admin"].refresh_from_db()
    assert (world["admin"].access_level, world["admin"].status) == ("admin", "active")


def test_with_a_second_admin_the_first_can_be_demoted(op_client, svc):
    assert post_change(op_client, svc["admin"], access_level="user").status_code == 302


def test_promote_and_activate_in_one_submission_repairs_a_company_without_admins(op_client, world):
    from apps.accounts.models import Company

    empty = Company.objects.create(name="Empty", slug="empty")
    m = world["member"](empty, "first@example.com", "user", status="pending")
    assert post_change(op_client, m, access_level="admin", status="active").status_code == 302
    m.refresh_from_db()
    assert (m.access_level, m.status) == ("admin", "active")


def test_operator_cannot_edit_their_own_membership(client, svc):
    own = svc["member"](svc["c1"], "self@example.com", "user")
    own.user.is_staff = own.user.is_superuser = True
    own.user.save()
    client.force_login(own.user)
    refused(post_change(client, own, access_level="read_only"), "cannot_edit_self")
    own.refresh_from_db()
    assert own.access_level == "user"


def test_job_roles_and_overrides_survive_removal(op_client, svc, roles):
    m = svc["manager"]
    assign_job_role(m, roles["a_sales"])
    overrides = MembershipPermission.objects.filter(membership=m).count()
    assert post_change(op_client, m, status="removed").status_code == 302
    assert list(m.job_roles.all()) == [roles["a_sales"]]
    assert MembershipPermission.objects.filter(membership=m).count() == overrides == 1


def test_no_change_means_no_service_call_and_no_log(op_client, svc):
    r = post_change(op_client, svc["user"])
    assert r.status_code == 302
    assert not AccessChangeLog.objects.exists()


def test_inline_job_role_change_still_works_with_a_level_change(op_client, svc, roles):
    r = post_change(op_client, svc["user"], access_level="read_only", new_roles=[roles["a_sales"]])
    assert r.status_code == 302
    assert list(svc["user"].job_roles.all()) == [roles["a_sales"]]
