import pytest

from apps.access import actors
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role
from apps.access.services import set_membership_status

pytestmark = pytest.mark.django_db


def code(exc):
    return exc.value.code


def api(m):
    return actors.Actor.api(m)


def fresh(m):
    return CompanyMembership.objects.get(pk=m.pk)


@pytest.mark.parametrize(
    "start,new,ok",
    [("pending", "active", True), ("pending", "removed", True), ("active", "removed", True),
     ("removed", "active", True), ("active", "pending", False), ("removed", "pending", False)],
)
def test_transition_matrix(svc, start, new, ok):
    target = svc["member"](svc["c1"], f"t-{start}-{new}@example.com", "user", status=start)
    if ok:
        assert set_membership_status(api(svc["admin"]), target, new).changed
        assert fresh(target).status == new
    else:
        with pytest.raises(AccessValidationError) as e:
            set_membership_status(api(svc["admin"]), target, new)
        assert code(e) == "invalid_transition"


def test_unknown_status_and_no_op(svc):
    with pytest.raises(AccessValidationError) as e:
        set_membership_status(api(svc["admin"]), svc["user"], "banished")
    assert code(e) == "invalid_status"
    assert not set_membership_status(api(svc["admin"]), svc["user"], "active").changed
    assert AccessChangeLog.objects.count() == 0


def test_only_admins_and_operators_change_status_not_manage_access_holders(svc):
    with pytest.raises(AccessDenied) as e:
        set_membership_status(api(svc["manager"]), svc["user"], "removed")
    assert code(e) == "not_authorized"
    assert fresh(svc["user"]).status == "active"
    assert set_membership_status(actors.Actor.system(), svc["user"], "removed").changed


def test_nobody_changes_their_own_status(svc):
    with pytest.raises(AccessDenied) as e:
        set_membership_status(api(svc["admin"]), svc["admin"], "removed")
    assert code(e) == "cannot_edit_self"


def test_joined_at_is_set_once_on_first_activation_only(svc):
    target = svc["member"](svc["c1"], "new@example.com", "user", status="pending")
    assert target.joined_at is None
    set_membership_status(api(svc["admin"]), target, "active")
    first = fresh(target).joined_at
    assert first is not None
    set_membership_status(api(svc["admin"]), target, "removed")
    set_membership_status(api(svc["admin"]), target, "active")
    assert fresh(target).joined_at == first


def test_removal_and_reactivation_keep_job_roles_and_overrides(svc):
    role = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    assign_job_role(svc["user"], role)
    MembershipPermission.objects.create(
        membership=svc["user"], permission=svc["catalog"]["leads.delete"], effect="grant"
    )
    set_membership_status(api(svc["admin"]), svc["user"], "removed")
    assert list(fresh(svc["user"]).job_roles.all()) == [role]
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 1
    set_membership_status(api(svc["admin"]), svc["user"], "active")
    assert list(fresh(svc["user"]).job_roles.all()) == [role]
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 1


def test_the_last_active_admin_cannot_be_removed(svc):
    set_membership_status(api(svc["admin"]), svc["admin2"], "removed")
    with pytest.raises(AccessValidationError) as e:
        set_membership_status(actors.Actor.system(), svc["admin"], "removed")
    assert code(e) == "last_admin"
    assert fresh(svc["admin"]).status == "active"


def test_a_pending_admin_can_be_removed_freely_and_an_admin_can_return(svc):
    pending = svc["member"](svc["c1"], "padmin@example.com", "admin", status="pending")
    assert set_membership_status(api(svc["admin"]), pending, "removed").changed
    set_membership_status(api(svc["admin"]), svc["admin2"], "removed")
    assert set_membership_status(api(svc["admin"]), svc["admin2"], "active").changed


def test_status_log_entry(svc):
    set_membership_status(api(svc["admin"]), svc["user"], "removed")
    entry = AccessChangeLog.objects.get()
    assert (entry.kind, entry.old_value, entry.new_value, entry.permission_id) == (
        "status", "active", "removed", None
    )


def test_actor_in_another_company_is_rejected(svc):
    other_admin = svc["member"](svc["c2"], "oadmin@example.com", "admin")
    with pytest.raises(AccessDenied) as e:
        set_membership_status(api(other_admin), svc["user"], "removed")
    assert code(e) == "cross_company"
