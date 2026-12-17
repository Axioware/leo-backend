"""
An override must be valid in BOTH the registry and the catalog row (D3). The
catalog is edited directly here to stand for a process whose registry is older
than the last sync. Locking itself is tested in tests/pg.
"""

import pytest

from apps.access import actors
from apps.access.exceptions import AccessValidationError
from apps.access.models import MembershipPermission, Permission
from apps.access.services import (
    OverrideSpec,
    clear_permission_override,
    set_permission_override,
    set_permission_overrides,
)

SYSTEM = actors.Actor.system()


@pytest.mark.parametrize(
    "fields, member, spec, code",
    [
        ({"is_active": False}, "user", OverrideSpec("leads.delete", "grant"), "permission_retired"),
        ({"choices": ["own", "everyone"]}, "user", OverrideSpec("leads.scope", "grant", "all"),
         "invalid_override_value"),
        ({"kind": "choice", "choices": ["no", "yes"]}, "user",
         OverrideSpec("leads.delete", "grant"), "invalid_override_value"),
        ({"kind": "choice", "choices": ["no", "yes"]}, "user",
         OverrideSpec("leads.delete", "deny"), "invalid_override_value"),
        ({"admin_only": True}, "user", OverrideSpec("leads.delete", "grant"),
         "permission_admin_only"),
        ({"read_only_safe": False}, "ro", OverrideSpec("leads.view", "grant"), "read_only_clamp"),
        # The registry stays binding when the catalog is the looser of the two.
        ({"admin_only": False}, "user", OverrideSpec("contract_templates.switch", "grant"),
         "permission_admin_only"),
        ({"read_only_safe": True}, "ro", OverrideSpec("leads.delete", "grant"), "read_only_clamp"),
        ({"choices": ["own", "all", "everyone"]}, "user",
         OverrideSpec("leads.scope", "grant", "everyone"), "invalid_override_value"),
    ],
)
def test_the_stricter_of_registry_and_catalog_wins(world, fields, member, spec, code):
    Permission.objects.filter(code=spec.code).update(**fields)
    with pytest.raises(AccessValidationError) as error:
        set_permission_override(SYSTEM, world[member], spec)
    assert error.value.code == code
    assert not MembershipPermission.objects.exists()


def test_unchanged_and_cleared_overrides_are_not_revalidated(world):
    target = world["user"]
    kept = OverrideSpec("leads.delete", "grant")
    set_permission_override(SYSTEM, target, kept)
    Permission.objects.filter(code="leads.delete").update(is_active=False, admin_only=True)

    result = set_permission_overrides(SYSTEM, target, [kept, OverrideSpec("leads.view", "deny")])
    assert [e.permission.code for e in result.log_entries] == ["leads.view"]
    assert clear_permission_override(SYSTEM, target, "leads.delete").changed
