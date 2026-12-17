import pytest

from apps.access import actors
from apps.access.exceptions import AccessDenied
from apps.access.models import MembershipPermission
from apps.access.services import OverrideSpec as O
from apps.access.services import set_permission_overrides, set_permission_override, clear_permission_override

pytestmark = pytest.mark.django_db


def code(exc):
    return exc.value.code


def manager_holds(svc, *grants):
    for c, v in grants:
        MembershipPermission.objects.create(
            membership=svc["manager"], permission=svc["catalog"][c], effect="grant", value=v
        )


def manage(svc, target, *specs):
    return set_permission_overrides(actors.Actor.api(svc["manager"]), svc[target], list(specs))


def test_boolean_cannot_grant_what_the_manager_does_not_hold(svc):
    with pytest.raises(AccessDenied) as e:
        manage(svc, "user", O("leads.delete", "grant"))
    assert code(e) == "exceeds_grant_ceiling"


def test_boolean_can_grant_what_the_manager_holds(svc):
    manager_holds(svc, ("leads.delete", ""))
    assert manage(svc, "user", O("leads.delete", "grant")).changed


def test_baseline_permissions_the_manager_holds_can_be_regranted_after_a_deny(svc):
    manage_admin = set_permission_override(
        actors.Actor.api(svc["admin"]), svc["user"], O("leads.create", "deny")
    )
    assert manage_admin.changed
    # the manager (a User) holds leads.create by baseline, so lifting the deny is fine
    assert clear_permission_override(actors.Actor.api(svc["manager"]), svc["user"], "leads.create").changed


def test_clearing_a_deny_is_a_raise_the_manager_must_be_able_to_match(svc):
    admin = actors.Actor.api(svc["admin"])
    set_permission_override(admin, svc["user"], O("leads.create", "deny"))
    set_permission_override(admin, svc["manager"], O("leads.create", "deny"))  # manager lacks it
    with pytest.raises(AccessDenied) as e:
        clear_permission_override(actors.Actor.api(svc["manager"]), svc["user"], "leads.create")
    assert code(e) == "exceeds_grant_ceiling"
    assert MembershipPermission.objects.get(
        membership=svc["user"], permission__code="leads.create"
    ).effect == "deny"


@pytest.mark.parametrize(
    "held,requested,ok",
    [
        (None, "all", False),      # manager has only the User baseline: scope "own"
        ("own", "all", False),
        ("all", "all", True),
        ("all", "own", True),
    ],
)
def test_ordered_choice_leads_scope(svc, held, requested, ok):
    if held == "all":
        manager_holds(svc, ("leads.scope", "all"))
    target = "user"
    if ok:
        assert manage(svc, target, O("leads.scope", "grant", requested)).changed
    else:
        with pytest.raises(AccessDenied) as e:
            manage(svc, target, O("leads.scope", "grant", requested))
        assert code(e) == "exceeds_grant_ceiling"


@pytest.mark.parametrize(
    "held,requested,ok",
    [
        ("overview", "detailed", False),
        ("overview", "overview", True),
        ("detailed", "overview", True),
        ("detailed", "detailed", True),
    ],
)
def test_ordered_choice_reports_level(svc, held, requested, ok):
    manager_holds(svc, ("reports.level", held))
    if ok:
        assert manage(svc, "user", O("reports.level", "grant", requested)).changed
    else:
        with pytest.raises(AccessDenied) as e:
            manage(svc, "user", O("reports.level", "grant", requested))
        assert code(e) == "exceeds_grant_ceiling"


def test_lowering_never_needs_the_permission(svc):
    # the manager does NOT hold leads.delete / reports.level but may take them away
    set_permission_overrides(actors.Actor.api(svc["admin"]), svc["user"],
                             [O("leads.delete", "grant"), O("reports.level", "grant", "detailed")])
    result = manage(svc, "user", O("leads.delete", "deny"), O("reports.level", "deny"))
    assert result.changed


def test_replace_all_that_clears_a_grant_is_a_lowering_and_is_allowed(svc):
    set_permission_override(actors.Actor.api(svc["admin"]), svc["user"], O("leads.delete", "grant"))
    assert manage(svc, "user").changed  # replace with nothing


def test_unchanged_entries_are_not_rechecked_only_gains_are(svc):
    """The manager lacks reports.level; an Admin-set value stays untouched while a held perm is added."""
    set_permission_override(
        actors.Actor.api(svc["admin"]), svc["user"], O("reports.level", "grant", "detailed")
    )
    manager_holds(svc, ("leads.delete", ""))
    result = manage(
        svc, "user", O("reports.level", "grant", "detailed"), O("leads.delete", "grant")
    )
    assert result.changed and [e.permission.code for e in result.log_entries] == ["leads.delete"]


def test_admins_and_operators_skip_the_ceiling(svc):
    assert set_permission_overrides(
        actors.Actor.api(svc["admin"]), svc["user"], [O("leads.delete", "grant")]
    ).changed
    assert set_permission_overrides(
        actors.Actor.system(), svc["user"],
        [O("leads.delete", "grant"), O("reports.level", "grant", "detailed")],
    ).changed


def test_a_manager_may_pass_on_manage_access_it_holds(svc):
    """Documented behaviour: holding a permission is enough to hand it on."""
    assert manage(svc, "user", O("team.manage_access", "grant")).changed
