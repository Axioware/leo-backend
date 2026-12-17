import pytest

from apps.access import actors, resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec as O,
    clear_permission_override,
    set_permission_override,
    set_permission_overrides,
)

pytestmark = pytest.mark.django_db


def code(exc):
    return exc.value.code


def api(m):
    return actors.Actor.api(m)


def stored(m):
    return {
        o.permission.code: (o.effect, o.value)
        for o in MembershipPermission.objects.filter(membership=m).select_related("permission")
    }


def test_grant_and_deny_boolean_and_choice(svc):
    result = set_permission_overrides(
        api(svc["admin"]), svc["user"],
        [O("leads.delete", "grant"), O("leads.create", "deny"), O("leads.scope", "grant", "all")],
    )
    assert result.changed and len(result.log_entries) == 3
    assert stored(svc["user"]) == {
        "leads.delete": ("grant", ""), "leads.create": ("deny", ""), "leads.scope": ("grant", "all"),
    }
    eff = resolver.get_effective(svc["user"])
    assert eff.allows("leads.delete") and not eff.allows("leads.create")
    assert eff.allows("leads.scope", "all")


def test_replace_all_clears_what_is_not_listed(svc):
    set_permission_overrides(api(svc["admin"]), svc["user"],
                             [O("leads.delete", "grant"), O("leads.create", "deny")])
    result = set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.delete", "grant")])
    assert stored(svc["user"]) == {"leads.delete": ("grant", "")}
    assert [(e.kind, e.old_value, e.new_value) for e in result.log_entries] == [("cleared", "deny", "")]


def test_unchanged_request_is_a_no_op_without_log_entries(svc):
    set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.delete", "grant")])
    before = AccessChangeLog.objects.count()
    assert not set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.delete", "grant")]).changed
    assert AccessChangeLog.objects.count() == before


def test_changing_an_existing_override_updates_it_and_logs_old_and_new(svc):
    set_permission_override(api(svc["admin"]), svc["user"], O("leads.scope", "grant", "all"))
    result = set_permission_override(api(svc["admin"]), svc["user"], O("leads.scope", "deny"))
    assert stored(svc["user"]) == {"leads.scope": ("deny", "")}
    e = result.log_entries[0]
    assert (e.kind, e.old_value, e.new_value) == ("deny", "grant:all", "deny")
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 1


def test_single_override_set_and_clear_leave_others_alone(svc):
    set_permission_override(api(svc["admin"]), svc["user"], O("leads.delete", "grant"))
    set_permission_override(api(svc["admin"]), svc["user"], O("leads.create", "deny"))
    assert set(stored(svc["user"])) == {"leads.delete", "leads.create"}
    clear_permission_override(api(svc["admin"]), svc["user"], "leads.delete")
    assert set(stored(svc["user"])) == {"leads.create"}
    assert not clear_permission_override(api(svc["admin"]), svc["user"], "leads.delete").changed


def test_granted_by_and_log_actor_are_the_acting_membership(svc):
    set_permission_override(api(svc["admin"]), svc["user"], O("leads.delete", "grant"))
    row = MembershipPermission.objects.get(membership=svc["user"])
    assert row.granted_by_id == svc["admin"].pk and row.company_id == svc["c1"].pk
    entry = AccessChangeLog.objects.get()
    assert (entry.kind, entry.permission.code, entry.new_value, entry.actor_id) == (
        "grant", "leads.delete", "grant", svc["admin"].pk
    )


def test_system_actor_leaves_granted_by_empty(svc):
    set_permission_override(actors.Actor.system(), svc["user"], O("leads.delete", "grant"))
    assert MembershipPermission.objects.get(membership=svc["user"]).granted_by_id is None


@pytest.mark.parametrize(
    "spec,expected",
    [
        (O("leads.nope", "grant"), "unknown_permission"),
        (O("leads.delete", "grant", "x"), "invalid_override_value"),
        (O("leads.scope", "grant", "bogus"), "invalid_override_value"),
        (O("leads.scope", "grant"), "invalid_override_value"),
        (O("leads.delete", "maybe"), "invalid_override_value"),
        (O("leads.scope", "deny", "all"), "invalid_override_value"),
    ],
)
def test_invalid_specs_rejected(svc, spec, expected):
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["user"], [spec])
    assert code(e) == expected
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 0
    assert AccessChangeLog.objects.count() == 0


def test_duplicate_codes_in_one_request_rejected(svc):
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["user"],
                                 [O("leads.delete", "grant"), O("leads.delete", "deny")])
    assert code(e) == "duplicate_permission"


def test_retired_and_uncatalogued_permissions_rejected(svc):
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.delete", "grant")])
    assert code(e) == "permission_retired"
    Permission.objects.filter(code="leads.create").delete()
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.create", "deny")])
    assert code(e) == "permission_not_in_catalog"


@pytest.mark.parametrize("who", ["admin", None])
def test_admin_only_permissions_are_never_granted_to_non_admins(svc, who):
    actor = api(svc["admin"]) if who else actors.Actor.system()  # even trusted callers
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(actor, svc["user"], [O("contract_templates.switch", "grant")])
    assert code(e) == "permission_admin_only"
    # denying an admin-only permission is harmless and allowed
    assert set_permission_overrides(actor, svc["user"], [O("contract_templates.switch", "deny")]).changed


def test_read_only_members_only_receive_read_only_safe_grants(svc):
    for bad in ("leads.delete", "leads.create", "settings.billing", "contracts.send"):
        with pytest.raises(AccessValidationError) as e:
            set_permission_overrides(api(svc["admin"]), svc["ro"], [O(bad, "grant")])
        assert code(e) == "read_only_clamp", bad
    assert set_permission_overrides(
        api(svc["admin"]), svc["ro"],
        [O("reports.level", "grant", "detailed"), O("reports.active_deals", "grant"),
         O("leads.view", "deny")],
    ).changed


def test_read_only_clamp_still_holds_when_trusted_actors_try(svc):
    with pytest.raises(AccessValidationError):
        set_permission_overrides(actors.Actor.system(), svc["ro"], [O("leads.delete", "grant")])


def test_admins_take_no_overrides_but_leftovers_can_be_cleared(svc):
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["admin2"], [O("leads.delete", "deny")])
    assert code(e) == "admin_overrides_not_allowed"
    MembershipPermission.objects.create(
        membership=svc["admin2"], permission=svc["catalog"]["leads.delete"], effect="deny"
    )  # left over from before a promotion
    assert set_permission_overrides(api(svc["admin"]), svc["admin2"], []).changed
    assert MembershipPermission.objects.filter(membership=svc["admin2"]).count() == 0


def test_removed_target_rejected(svc):
    from apps.accounts.models import CompanyMembership

    CompanyMembership.objects.filter(pk=svc["user"].pk).update(status="removed")
    with pytest.raises(AccessValidationError) as e:
        set_permission_overrides(api(svc["admin"]), svc["user"], [O("leads.delete", "grant")])
    assert code(e) == "target_removed"


def test_authorization_and_self_rules(svc):
    with pytest.raises(AccessDenied) as e:
        set_permission_overrides(api(svc["user"]), svc["ro"], [O("leads.view", "deny")])
    assert code(e) == "not_authorized"
    with pytest.raises(AccessDenied) as e:
        set_permission_overrides(api(svc["manager"]), svc["manager"], [O("leads.delete", "grant")])
    assert code(e) == "cannot_edit_self"
    with pytest.raises(AccessDenied) as e:
        set_permission_overrides(api(svc["manager"]), svc["admin2"], [])
    assert code(e) == "only_admin_manages_admin"


def test_target_from_another_company_is_rejected_for_the_actor(svc):
    with pytest.raises(AccessDenied) as e:
        set_permission_overrides(api(svc["admin"]), svc["other"], [O("leads.delete", "grant")])
    assert code(e) == "cross_company"


def test_failure_midway_leaves_no_partial_rows_or_logs(svc, monkeypatch):
    from apps.access import services

    calls = []
    real = services._log

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return real(*a, **k)

    monkeypatch.setattr(services, "_log", flaky)
    with pytest.raises(RuntimeError):
        set_permission_overrides(api(svc["admin"]), svc["user"],
                                 [O("leads.delete", "grant"), O("leads.create", "deny")])
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 0
    assert AccessChangeLog.objects.count() == 0
