import pytest

from apps.access import actors
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import change_access_level
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role

pytestmark = pytest.mark.django_db


def code(exc):
    return exc.value.code


def api(m):
    return actors.Actor.api(m)


def level(m):
    return CompanyMembership.objects.get(pk=m.pk).access_level


def test_admin_changes_levels_and_each_change_is_logged(svc):
    for new in ("read_only", "user", "admin"):
        result = change_access_level(api(svc["admin"]), svc["user"], new)
        assert result.changed and level(svc["user"]) == new
    entries = list(AccessChangeLog.objects.order_by("created_at"))
    assert [(e.kind, e.old_value, e.new_value) for e in entries] == [
        ("access_level", "user", "read_only"),
        ("access_level", "read_only", "user"),
        ("access_level", "user", "admin"),
    ]
    assert all(e.target_id == svc["user"].pk and e.company_id == svc["c1"].pk for e in entries)


def test_same_level_is_a_no_op_without_a_log_entry(svc):
    result = change_access_level(api(svc["admin"]), svc["user"], "user")
    assert not result.changed and AccessChangeLog.objects.count() == 0


def test_invalid_level_and_removed_target_rejected(svc):
    with pytest.raises(AccessValidationError) as e:
        change_access_level(api(svc["admin"]), svc["user"], "superadmin")
    assert code(e) == "invalid_access_level"
    CompanyMembership.objects.filter(pk=svc["user"].pk).update(status="removed")
    with pytest.raises(AccessValidationError) as e:
        change_access_level(api(svc["admin"]), svc["user"], "read_only")
    assert code(e) == "target_removed"


def test_pending_target_may_be_changed(svc):
    pending = svc["member"](svc["c1"], "pending@example.com", "user", status="pending")
    assert change_access_level(api(svc["admin"]), pending, "read_only").changed


def grant(svc, who, code, value=""):
    MembershipPermission.objects.create(
        membership=svc[who], permission=svc["catalog"][code], effect="grant", value=value
    )


def test_user_to_read_only_raises_lead_visibility_so_the_ceiling_applies(svc):
    """Read Only defaults to leads.scope=all, User to own: this is a RISE in scope."""
    with pytest.raises(AccessDenied) as e:
        change_access_level(api(svc["manager"]), svc["user"], "read_only")
    assert code(e) == "exceeds_grant_ceiling"
    grant(svc, "manager", "leads.scope", "all")
    assert change_access_level(api(svc["manager"]), svc["user"], "read_only").changed


def test_manager_can_change_users_but_not_admins_or_create_admins(svc):
    grant(svc, "manager", "leads.scope", "all")
    assert change_access_level(api(svc["manager"]), svc["user"], "read_only").changed
    with pytest.raises(AccessDenied) as e:
        change_access_level(api(svc["manager"]), svc["admin2"], "user")
    assert code(e) == "only_admin_manages_admin"
    with pytest.raises(AccessDenied) as e:
        change_access_level(api(svc["manager"]), svc["ro"], "admin")
    assert code(e) == "only_admin_creates_admin"
    assert level(svc["admin2"]) == "admin" and level(svc["ro"]) == "read_only"


def test_manager_cannot_lift_read_only_to_user_without_holding_what_it_gains(svc):
    MembershipPermission.objects.create(
        membership=svc["manager"], permission=svc["catalog"]["leads.create"], effect="deny"
    )
    with pytest.raises(AccessDenied) as e:
        change_access_level(api(svc["manager"]), svc["ro"], "user")
    assert code(e) == "exceeds_grant_ceiling"
    assert level(svc["ro"]) == "read_only"


def test_manager_can_lift_read_only_to_user_when_it_holds_what_it_gains(svc):
    assert change_access_level(api(svc["manager"]), svc["ro"], "user").changed


def test_lowering_is_always_allowed_to_a_manager(svc):
    grant(svc, "manager", "leads.scope", "all")  # Read Only's scope rises (see above)
    MembershipPermission.objects.create(
        membership=svc["manager"], permission=svc["catalog"]["leads.create"], effect="deny"
    )
    assert change_access_level(api(svc["manager"]), svc["user"], "read_only").changed


# --- last active Admin ------------------------------------------------------

def test_the_last_active_admin_cannot_be_demoted(svc):
    change_access_level(api(svc["admin"]), svc["admin2"], "user")  # now one Admin left
    with pytest.raises(AccessValidationError) as e:
        change_access_level(actors.Actor.system(), svc["admin"], "user")  # even trusted callers
    assert code(e) == "last_admin"
    assert level(svc["admin"]) == "admin"


def test_one_of_two_admins_can_be_demoted(svc):
    assert change_access_level(api(svc["admin"]), svc["admin2"], "user").changed


@pytest.mark.parametrize("status", ["pending", "removed"])
def test_inactive_admins_do_not_count_as_active_admins(svc, status):
    CompanyMembership.objects.filter(pk=svc["admin2"].pk).update(status=status)
    with pytest.raises(AccessValidationError) as e:
        change_access_level(actors.Actor.system(), svc["admin"], "user")
    assert code(e) == "last_admin"


def test_a_company_with_no_admin_can_be_repaired(svc):
    CompanyMembership.objects.filter(pk__in=[svc["admin"].pk, svc["admin2"].pk]).update(status="removed")
    assert change_access_level(actors.Actor.system(), svc["user"], "admin").changed
    assert level(svc["user"]) == "admin"


def test_other_companies_admins_do_not_count(svc):
    svc["member"](svc["c2"], "c2admin@example.com", "admin")
    change_access_level(api(svc["admin"]), svc["admin2"], "user")
    with pytest.raises(AccessValidationError):
        change_access_level(actors.Actor.system(), svc["admin"], "user")


# --- kept data / atomicity --------------------------------------------------

def test_overrides_and_job_roles_are_kept_when_the_level_changes(svc):
    MembershipPermission.objects.create(
        membership=svc["user"], permission=svc["catalog"]["leads.delete"], effect="grant"
    )
    role = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    assign_job_role(svc["user"], role)
    change_access_level(api(svc["admin"]), svc["user"], "read_only")
    change_access_level(api(svc["admin"]), svc["user"], "user")
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 1
    assert list(svc["user"].job_roles.all()) == [role]


def test_a_failure_while_logging_rolls_back_the_change(svc, monkeypatch):
    from apps.access import services

    def boom(*a, **k):
        raise RuntimeError("log failed")

    monkeypatch.setattr(services, "_log", boom)
    with pytest.raises(RuntimeError):
        change_access_level(api(svc["admin"]), svc["user"], "read_only")
    assert level(svc["user"]) == "user" and AccessChangeLog.objects.count() == 0
