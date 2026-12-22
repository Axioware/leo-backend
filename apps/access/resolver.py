"""
Effective permissions of one CompanyMembership.

Resolution order (the same for every caller):
  1. A membership that is not ACTIVE has nothing.
  2. Admin gets the highest value of every permission; overrides are ignored.
  3. User and Read Only start from the registry baseline for their access
     level, then the membership's overrides apply:
       grant -> boolean True / choice raised to at least the granted value
                (admin-only permissions are never granted)
       deny  -> boolean False / choice lowered to its lowest value
  4. Read Only clamp, applied LAST: every permission that is not
     ``read_only_safe`` is forced to its lowest value, whatever was stored.
Job roles are not consulted.

No caching: every call reads the membership instance it is given and one query
for its overrides, so an access change applies on the very next call. The
caller must pass a membership loaded for THIS request/operation (as
``resolve_tenant`` does); a long-lived instance would carry stale status or
access level.
"""

from dataclasses import dataclass
from types import MappingProxyType

from . import registry
from .models import MembershipPermission

_ACTIVE = "active"  # CompanyMembership.Status.ACTIVE (kept literal: no accounts import cycle)


@dataclass(frozen=True)
class EffectivePermissions:
    access_level: str
    active: bool
    values: MappingProxyType

    def value(self, code):
        registry.get_definition(code)  # unknown code raises, never denies silently
        return self.values[code]

    def allows(self, code, minimum=None):
        """
        Boolean permission: True if held. Choice permission: pass ``minimum``
        (a choice); True if the effective value ranks at or above it.
        """
        definition = registry.get_definition(code)
        value = self.values[code]
        if definition.kind == registry.BOOLEAN:
            return bool(value)
        if minimum is None:
            raise ValueError(f"{code} is a choice permission; pass minimum=")
        if minimum not in definition.choices:
            raise ValueError(f"{minimum!r} is not a choice of {code}")
        return definition.rank(value) >= definition.rank(minimum)


def resolve_values(access_level, active, overrides=()):
    """
    Pure resolution: no database access. ``overrides`` is an iterable of
    ``(code, permission_is_active, effect, value)``. Returns {code: value}.
    ``get_effective`` and the management services (grant ceiling) both use it,
    so there is exactly one implementation of the rules above.
    """
    definitions = registry.all_definitions()

    if not active:
        return {d.code: d.lowest for d in definitions}
    if access_level == registry.ADMIN:
        return {d.code: d.highest for d in definitions}

    values = {d.code: d.baseline(access_level) for d in definitions}
    for code, is_active, effect, value in overrides:
        try:
            definition = registry.get_definition(code)
        except registry.UnknownPermission:
            continue  # retired code still stored: ignored
        if not is_active:
            continue
        if effect == "deny":
            values[code] = definition.lowest
        elif effect == "grant" and not definition.admin_only:
            if definition.kind == registry.BOOLEAN:
                values[code] = True
            elif value in definition.choices:
                if definition.rank(value) > definition.rank(values[code]):
                    values[code] = value

    if access_level == registry.READ_ONLY:
        for d in definitions:
            if not d.read_only_safe:
                values[d.code] = d.lowest
    return values


def get_effective(membership):
    active = membership.status == _ACTIVE
    level = membership.access_level
    if not active or level == registry.ADMIN:
        rows = ()  # nothing to read: no query
    else:
        rows = MembershipPermission.objects.filter(
            company_id=membership.company_id, membership_id=membership.pk
        ).values_list("permission__code", "permission__is_active", "effect", "value")
    values = resolve_values(level, active, rows)
    return EffectivePermissions(level, active, MappingProxyType(values))


def get_effective_many(memberships):
    """
    ``{membership pk: EffectivePermissions}`` for many memberships, exactly as ``get_effective``
    would give each one (same ``resolve_values``), with the overrides of all of them read in ONE
    query instead of one per membership. Admins and non-active memberships need no rows, as above.
    Each membership instance must be loaded for this request/operation, as for ``get_effective``.
    """
    memberships = list(memberships)
    wanted = [m.pk for m in memberships if m.status == _ACTIVE and m.access_level != registry.ADMIN]
    rows = {pk: [] for pk in wanted}
    if wanted:
        for membership_id, *row in MembershipPermission.objects.filter(membership_id__in=wanted).values_list(
            "membership_id", "permission__code", "permission__is_active", "effect", "value"
        ):
            rows[membership_id].append(tuple(row))
    result = {}
    for m in memberships:
        active = m.status == _ACTIVE
        values = resolve_values(m.access_level, active, rows.get(m.pk, ()))
        result[m.pk] = EffectivePermissions(m.access_level, active, MappingProxyType(values))
    return result


def get_effective_with_overrides(membership):
    """
    ``(EffectivePermissions, stored override rows)`` for one membership, from ONE query: what
    ``get_effective`` gives (same ``resolve_values``, same rules: Admins and non-active
    memberships ignore their rows) plus the rows themselves, as
    ``(code, permission_is_active, effect, value)`` ordered by code, for a member's access card
    (Stage 11.2). Rows are returned even where they have no effect (an Admin's, a retired
    permission's), because they are still stored.
    """
    rows = tuple(
        MembershipPermission.objects.filter(company_id=membership.company_id, membership_id=membership.pk)
        .order_by("permission__code")
        .values_list("permission__code", "permission__is_active", "effect", "value")
    )
    active = membership.status == _ACTIVE
    used = rows if active and membership.access_level != registry.ADMIN else ()
    values = resolve_values(membership.access_level, active, used)
    return EffectivePermissions(membership.access_level, active, MappingProxyType(values)), rows


def has_perm(membership, code, minimum=None):
    return get_effective(membership).allows(code, minimum)
