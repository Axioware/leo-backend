import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.access import registry, resolver
from apps.access.models import MembershipPermission, Permission
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role

pytestmark = pytest.mark.django_db


def override(world, member, code, effect, value="", **kw):
    return MembershipPermission.objects.create(
        membership=member, permission=world["catalog"][code], effect=effect, value=value, **kw
    )


def test_admin_gets_highest_of_everything_and_ignores_overrides(world):
    override(world, world["admin"], "leads.delete", "deny")
    override(world, world["admin"], "leads.scope", "deny")
    eff = resolver.get_effective(world["admin"])
    assert all(eff.values[d.code] == d.highest for d in registry.all_definitions())


@pytest.mark.parametrize("key,idx", [("user", 1), ("ro", 2)])
def test_baseline_without_overrides_matches_the_pinned_matrix(world, key, idx):
    from .test_registry import EXPECTED_MATRIX

    eff = resolver.get_effective(world[key])
    assert dict(eff.values) == {c: row[idx] for c, row in EXPECTED_MATRIX.items()}


def test_user_defaults_to_own_leads_and_must_be_granted_all(world):
    assert resolver.get_effective(world["user"]).allows("leads.scope", "own")
    assert not resolver.get_effective(world["user"]).allows("leads.scope", "all")
    override(world, world["user"], "leads.scope", "grant", "all")
    assert resolver.get_effective(world["user"]).allows("leads.scope", "all")


def test_boolean_grant_and_deny_for_user(world):
    override(world, world["user"], "leads.delete", "grant")
    override(world, world["user"], "leads.create", "deny")
    eff = resolver.get_effective(world["user"])
    assert eff.allows("leads.delete") and not eff.allows("leads.create")


def test_choice_grant_raises_but_never_lowers(world):
    override(world, world["ro"], "leads.scope", "grant", "own")  # baseline is all
    assert resolver.get_effective(world["ro"]).value("leads.scope") == "all"
    override(world, world["user"], "reports.level", "grant", "overview")
    assert resolver.get_effective(world["user"]).value("reports.level") == "overview"


def test_choice_deny_drops_to_lowest(world):
    override(world, world["ro"], "leads.scope", "deny")
    assert resolver.get_effective(world["ro"]).value("leads.scope") == "own"


def test_admin_only_permission_cannot_be_granted(world):
    override(world, world["user"], "contract_templates.switch", "grant")
    assert not resolver.get_effective(world["user"]).allows("contract_templates.switch")


def test_read_only_clamp_beats_any_stored_grant(world):
    for code in ("leads.delete", "leads.create", "settings.billing", "contracts.send",
                 "seller_contacts.export", "team.manage_access"):
        override(world, world["ro"], code, "grant")
    override(world, world["ro"], "reports.level", "grant", "detailed")  # read-safe: allowed
    eff = resolver.get_effective(world["ro"])
    for code in ("leads.delete", "leads.create", "settings.billing", "contracts.send",
                 "seller_contacts.export", "team.manage_access"):
        assert not eff.allows(code), code
    assert eff.allows("reports.level", "detailed")


def test_read_only_can_be_denied_viewing(world):
    override(world, world["ro"], "leads.view", "deny")
    assert not resolver.get_effective(world["ro"]).allows("leads.view")


@pytest.mark.parametrize("status", ["pending", "removed"])
def test_inactive_memberships_have_nothing_even_admins(world, status):
    world["admin"].status = status
    eff = resolver.get_effective(world["admin"])
    assert not eff.active
    assert all(eff.values[d.code] == d.lowest for d in registry.all_definitions())


def test_retired_permission_overrides_are_ignored(world):
    override(world, world["user"], "leads.delete", "grant")
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    assert not resolver.get_effective(world["user"]).allows("leads.delete")


def test_job_roles_never_change_permissions(world):
    before = dict(resolver.get_effective(world["user"]).values)
    for slug, name in JobRole.DEFAULT_ROLES:
        role = JobRole.objects.create(company=world["c1"], name=name, slug=slug)
        assign_job_role(world["user"], role)
    assert dict(resolver.get_effective(world["user"]).values) == before
    manager = JobRole.objects.get(slug="manager")
    assert manager in world["user"].job_roles.all()
    assert not resolver.get_effective(world["user"]).allows("team.manage_access")


def test_no_staleness_changes_apply_on_the_next_call(world):
    assert not resolver.has_perm(world["user"], "leads.delete")
    row = override(world, world["user"], "leads.delete", "grant")
    assert resolver.has_perm(world["user"], "leads.delete")
    row.delete()
    assert not resolver.has_perm(world["user"], "leads.delete")
    world["user"].access_level = "admin"
    assert resolver.has_perm(world["user"], "leads.delete")


def test_overrides_of_another_membership_or_company_do_not_leak(world):
    override(world, world["other"], "leads.delete", "grant")  # other company's member
    override(world, world["ro"], "leads.view", "deny")
    assert not resolver.has_perm(world["user"], "leads.delete")
    assert resolver.has_perm(world["user"], "leads.view")


def test_query_budget(world):
    with CaptureQueriesContext(connection) as q:
        resolver.get_effective(world["user"])
    assert len(q) == 1
    with CaptureQueriesContext(connection) as q:
        resolver.get_effective(world["admin"])
    assert len(q) == 0
    world["user"].status = "removed"
    with CaptureQueriesContext(connection) as q:
        resolver.get_effective(world["user"])
    assert len(q) == 0


def test_allows_semantics(world):
    eff = resolver.get_effective(world["user"])
    with pytest.raises(registry.UnknownPermission):
        eff.allows("leads.nope")
    with pytest.raises(ValueError):
        eff.allows("leads.scope")  # choice needs minimum
    with pytest.raises(ValueError):
        eff.allows("leads.scope", "bogus")
    assert eff.allows("leads.view")


def test_effective_values_are_immutable(world):
    eff = resolver.get_effective(world["user"])
    with pytest.raises(TypeError):
        eff.values["leads.delete"] = True
