import pytest
from django.contrib.auth.models import Permission as AuthPermission

from apps.access import actors
from apps.access.exceptions import AccessDenied
from apps.access.models import AccessChangeLog
from apps.access.services import change_access_level
from apps.accounts.models import CompanyMembership, User

pytestmark = pytest.mark.django_db


def code(exc):
    return exc.value.code


def operator(email, *, staff=True, superuser=False, perm=False, active=True):
    user = User.objects.create_user(email=email, password="pw-12345!x")
    user.is_staff, user.is_superuser, user.is_active = staff, superuser, active
    user.save()
    if perm:
        user.user_permissions.add(AuthPermission.objects.get(codename="operate_company_access"))
    return user


# --- Actor identity --------------------------------------------------------

def test_actor_identities_never_mix():
    with pytest.raises(ValueError):
        actors.Actor(actors.API)  # no membership
    with pytest.raises(ValueError):
        actors.Actor(actors.API, membership_id=1, user_id=2)
    with pytest.raises(ValueError):
        actors.Actor(actors.DJANGO_ADMIN, membership_id=1, user_id=2)
    with pytest.raises(ValueError):
        actors.Actor(actors.SYSTEM, user_id=2)
    with pytest.raises(ValueError):
        actors.Actor("bogus")


def test_services_require_an_actor_object(svc):
    with pytest.raises(TypeError):
        change_access_level(svc["admin"], svc["user"], "read_only")


# --- membership actors -----------------------------------------------------

def test_stale_actor_instance_is_not_trusted(svc):
    stale = svc["admin2"]  # in memory: still an Admin
    CompanyMembership.objects.filter(pk=stale.pk).update(access_level="user")
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(stale), svc["user"], "read_only")
    assert code(e) == "not_authorized"


@pytest.mark.parametrize("status", ["pending", "removed"])
def test_inactive_actor_rejected(svc, status):
    CompanyMembership.objects.filter(pk=svc["admin2"].pk).update(status=status)
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(svc["admin2"]), svc["user"], "read_only")
    assert code(e) == "actor_inactive"


def test_actor_from_another_company_rejected(svc):
    other_admin = svc["member"](svc["c2"], "otheradmin@example.com", "admin")
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(other_admin), svc["user"], "read_only")
    assert code(e) == "cross_company"


def test_users_cannot_change_their_own_access(svc):
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(svc["admin"]), svc["admin"], "user")
    assert code(e) == "cannot_edit_self"
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(svc["manager"]), svc["manager"], "admin")
    assert code(e) == "cannot_edit_self"


def test_plain_user_and_read_only_cannot_manage_access(svc):
    for who in ("user", "ro"):
        with pytest.raises(AccessDenied) as e:
            change_access_level(actors.Actor.api(svc[who]), svc["other"] if False else svc["admin2"], "user")
        assert code(e) == "not_authorized"


def test_read_only_with_a_stored_manage_access_grant_is_still_denied(svc):
    from apps.access.models import MembershipPermission

    MembershipPermission.objects.create(
        membership=svc["ro"], permission=svc["catalog"]["team.manage_access"], effect="grant"
    )
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.api(svc["ro"]), svc["user"], "read_only")
    assert code(e) == "not_authorized"


# --- operators: explicit authority only ------------------------------------

def test_plain_staff_user_is_not_a_platform_operator(svc):
    staff = operator("staff@example.com", staff=True)
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.django_admin(staff), svc["user"], "read_only")
    assert code(e) == "operator_not_authorized"


@pytest.mark.parametrize(
    "kwargs",
    [dict(staff=False, perm=True), dict(staff=True, perm=True, active=False),
     dict(staff=False, superuser=True), dict(staff=True, superuser=True, active=False)],
)
def test_operator_needs_active_staff_with_the_permission(svc, kwargs):
    user = operator("op@example.com", **kwargs)
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.django_admin(user), svc["user"], "read_only")
    assert code(e) == "operator_not_authorized"


def test_staff_with_explicit_permission_and_superusers_are_operators(svc):
    granted = operator("granted@example.com", staff=True, perm=True)
    root = operator("root@example.com", staff=True, superuser=True)
    assert change_access_level(actors.Actor.django_admin(granted), svc["user"], "read_only").changed
    assert change_access_level(actors.Actor.django_admin(root), svc["user"], "user").changed


def test_operator_authority_is_checked_against_the_database_not_a_cached_user(svc):
    user = operator("revoked@example.com", staff=True, perm=True)
    actor = actors.Actor.django_admin(user)
    user.user_permissions.clear()  # revoked after the Actor was created
    with pytest.raises(AccessDenied):
        change_access_level(actor, svc["user"], "read_only")


def test_operator_bypasses_membership_authorization(svc):
    root = operator("root@example.com", staff=True, superuser=True)
    # an operator may change an Admin and create an Admin
    assert change_access_level(actors.Actor.django_admin(root), svc["admin2"], "user").changed
    assert change_access_level(actors.Actor.django_admin(root), svc["user"], "admin").changed


# --- identity recorded in the audit log ------------------------------------

def last_log():
    return AccessChangeLog.objects.latest("created_at")


def test_api_actor_is_logged_as_actor_only(svc):
    change_access_level(actors.Actor.api(svc["admin"]), svc["user"], "read_only")
    entry = last_log()
    assert (entry.source, entry.actor_id, entry.operator_id) == ("api", svc["admin"].pk, None)


def test_operator_with_active_membership_is_logged_as_that_membership(svc):
    root = svc["admin2"].user
    root.is_staff = root.is_superuser = True
    root.save()
    change_access_level(actors.Actor.django_admin(root), svc["user"], "read_only")
    entry = last_log()
    assert (entry.source, entry.actor_id, entry.operator_id) == ("django_admin", svc["admin2"].pk, None)


def test_operator_without_membership_is_logged_as_operator(svc):
    root = operator("root@example.com", staff=True, superuser=True)
    change_access_level(actors.Actor.django_admin(root), svc["user"], "read_only")
    entry = last_log()
    assert (entry.source, entry.actor_id, entry.operator_id) == ("django_admin", None, root.pk)


def test_operator_membership_must_be_active_to_be_recorded(svc):
    root = svc["admin2"].user
    root.is_staff = root.is_superuser = True
    root.save()
    CompanyMembership.objects.filter(pk=svc["admin2"].pk).update(status="removed")
    change_access_level(actors.Actor.django_admin(root), svc["user"], "read_only")
    entry = last_log()
    assert (entry.actor_id, entry.operator_id) == (None, root.pk)


def test_system_actor_logs_neither_actor_nor_operator(svc):
    change_access_level(actors.Actor.system(), svc["user"], "read_only")
    entry = last_log()
    assert (entry.source, entry.actor_id, entry.operator_id) == ("system", None, None)


def test_operator_cannot_change_their_own_membership(svc):
    root = svc["admin2"].user
    root.is_staff = root.is_superuser = True
    root.save()
    with pytest.raises(AccessDenied) as e:
        change_access_level(actors.Actor.django_admin(root), svc["admin2"], "user")
    assert code(e) == "cannot_edit_self"
