import pytest
from django.core.exceptions import ImproperlyConfigured

from apps.access import registry
from apps.accounts.models import CompanyMembership

T, F = True, False

# The complete default matrix, pinned. (admin, user, read_only). Changing a
# default in registry.py MUST change this table in the same review.
EXPECTED_MATRIX = {
    "leads.scope": ("all", "own", "all"),
    "leads.view": (T, T, T),
    "leads.create": (T, T, F),
    "leads.edit": (T, T, F),
    "leads.delete": (T, F, F),
    "pipeline_sales.view": (T, T, T),
    "pipeline_operations.view": (T, T, T),
    "seller_contacts.view": (T, T, T),
    "seller_contacts.export": (T, F, F),
    "operations_database.view": (T, T, T),
    "operations_database.export": (T, F, F),
    "dialer.use": (T, F, F),
    "activity.view": (T, T, T),
    "reports.level": ("detailed", "off", "off"),
    "reports.active_deals": (T, F, F),
    "reports.manager_analysis": (T, F, F),
    "settings.business": (T, F, F),
    "settings.pipelines": (T, F, F),
    "settings.deals": (T, F, F),
    "settings.phone_system": (T, F, F),
    "settings.compliance": (T, F, F),
    "settings.billing": (T, F, F),
    "billing.view": (T, T, T),
    "support.use": (T, T, T),
    "team.invites": (T, F, F),
    "team.teams": (T, F, F),
    "team.lead_distribution": (T, F, F),
    "team.default_seats": (T, F, F),
    "team.manage_access": (T, F, F),
    "team.manage_availability": (T, F, F),
    "ai.bot": (T, F, F),
    "ai.notes": (T, F, F),
    "ai.settings": (T, F, F),
    "automations.drip_campaigns": (T, F, F),
    "automations.pipeline_automations": (T, F, F),
    "automations.lead_filtering": (T, F, F),
    "contract_templates.edit": (T, F, F),
    "contract_templates.switch": (T, F, F),
    "contracts.send": (T, T, F),
}
EXPECTED_READ_ONLY_SAFE = {
    "leads.scope", "leads.view", "pipeline_sales.view", "pipeline_operations.view",
    "seller_contacts.view", "operations_database.view", "activity.view",
    "reports.level", "reports.active_deals", "reports.manager_analysis",
    "billing.view", "support.use",
}
EXPECTED_ADMIN_ONLY = {"contract_templates.switch"}
EXPECTED_ADMIN_GRANT_ONLY = {
    "team.invites", "team.teams", "team.lead_distribution", "team.default_seats",
    "team.manage_availability",  # Stage 11.4 Decision 4
}
EXPECTED_PROVISIONAL = {
    "pipeline_sales.view", "pipeline_operations.view", "seller_contacts.view",
    "operations_database.view", "activity.view", "reports.level",
}


def test_full_default_matrix_is_pinned():
    actual = {
        d.code: (d.admin, d.user, d.read_only) for d in registry.all_definitions()
    }
    assert actual == EXPECTED_MATRIX


def test_flag_sets_are_pinned():
    defs = registry.all_definitions()
    assert {d.code for d in defs if d.read_only_safe} == EXPECTED_READ_ONLY_SAFE
    assert {d.code for d in defs if d.admin_only} == EXPECTED_ADMIN_ONLY
    assert {d.code for d in defs if d.admin_grant_only} == EXPECTED_ADMIN_GRANT_ONLY
    assert {d.code for d in defs if d.provisional} == EXPECTED_PROVISIONAL


def test_access_level_constants_match_the_model():
    assert set(registry.ACCESS_LEVELS) == set(CompanyMembership.AccessLevel.values)


def test_leads_scope_decision_user_own_admin_all_read_only_all():
    d = registry.get_definition("leads.scope")
    assert (d.admin, d.user, d.read_only) == ("all", "own", "all")
    assert d.choices == ("own", "all")


def test_admin_always_highest_and_read_only_never_above_lowest_when_unsafe():
    for d in registry.all_definitions():
        assert d.admin == d.highest, d.code
        if not d.read_only_safe:
            assert d.read_only == d.lowest, d.code
        if d.admin_only:
            assert d.user == d.lowest and d.read_only == d.lowest, d.code


def test_codes_unique_lowercase_and_prefixed_by_module():
    codes = [d.code for d in registry.all_definitions()]
    assert len(codes) == len(set(codes))
    for d in registry.all_definitions():
        assert d.code == d.code.lower() and d.code.split(".")[0] == d.module


def test_no_job_role_concept_in_registry():
    text = open(registry.__file__).read().lower()
    assert "jobrole" not in text and "job_role" not in text


def test_unknown_code_raises_not_denies():
    with pytest.raises(registry.UnknownPermission):
        registry.get_definition("leads.nope")


@pytest.mark.parametrize(
    "code,effect,value,ok",
    [
        ("leads.delete", "grant", "", True),
        ("leads.delete", "grant", "x", False),
        ("leads.delete", "deny", "", True),
        ("leads.scope", "grant", "all", True),
        ("leads.scope", "grant", "bogus", False),
        ("leads.scope", "grant", "", False),
        ("leads.scope", "deny", "", True),
        ("leads.scope", "deny", "all", False),
        ("leads.delete", "maybe", "", False),
    ],
)
def test_validate_override(code, effect, value, ok):
    d = registry.get_definition(code)
    if ok:
        d.validate_override(effect, value)
    else:
        with pytest.raises(ValueError):
            d.validate_override(effect, value)


def test_choice_ordering_ranks():
    d = registry.get_definition("reports.level")
    assert [d.rank(c) for c in d.choices] == [0, 1, 2]
    assert (d.lowest, d.highest) == ("off", "detailed")


def test_integrity_check_rejects_a_bad_catalog(monkeypatch):
    bad = registry.PermissionDef(
        "x.bad", "x", registry.VIEW, "Bad", admin=True, user=True, read_only=True,
        read_only_safe=False,  # Read Only may not have a non-safe permission
    )
    monkeypatch.setattr(registry, "_CATALOG", registry._CATALOG + (bad,))
    with pytest.raises(ImproperlyConfigured):
        registry._validate_registry()
