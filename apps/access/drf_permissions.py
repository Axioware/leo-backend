"""
HasCompanyPermission: checks the view's declared permission requirements against
the membership's effective permissions (apps.access.resolver). Job roles are
never consulted.

DECLARING REQUIREMENTS on a view (``permission_required``):

    permission_required = "leads.view"                       # every method
    permission_required = ("leads.scope", "all")             # choice: (code, minimum)
    permission_required = ["leads.view", "leads.edit"]       # list: ALL must hold
    permission_required = {                                  # per action / method
        "list": "leads.view", "retrieve": "leads.view",
        "create": "leads.create", "partial_update": "leads.edit",
        "destroy": "leads.delete",
    }
    permission_required = MEMBER_ONLY                        # any active member

A viewset is keyed by ``action``, an APIView by lower-case HTTP method. HEAD
uses GET's requirement. OPTIONS needs a valid membership only. Methods the view
does not implement are left to DRF (405).

Fails loudly: a missing declaration, a missing action/method key, an unknown
code or a wrong minimum raises ImproperlyConfigured/UnknownPermission.

Object ownership (for example "own leads only") is NOT checked here; that
belongs to the Leads phase and is a separate layer from company isolation.
"""

from collections.abc import Mapping

from django.core.exceptions import ImproperlyConfigured
from rest_framework.permissions import BasePermission

from apps.common.drf import get_tenant

from . import registry, resolver

_EFFECTIVE_ATTR = "_company_effective_permissions_memo"


class _MemberOnly:
    def __repr__(self):
        return "MEMBER_ONLY"


MEMBER_ONLY = _MemberOnly()


def normalize(requirement, where="permission_required"):
    """Return a list of (code, minimum_or_None), validated against the registry."""
    if requirement is MEMBER_ONLY:
        return []
    if isinstance(requirement, str):
        items = [(requirement, None)]
    elif isinstance(requirement, tuple):
        if len(requirement) != 2:
            raise ImproperlyConfigured(f"{where}: a tuple must be (code, minimum).")
        items = [(requirement[0], requirement[1])]
    elif isinstance(requirement, list):
        if not requirement:
            raise ImproperlyConfigured(
                f"{where}: an empty list is not allowed; use MEMBER_ONLY explicitly."
            )
        items = []
        for entry in requirement:
            items += normalize(entry, where)
        return items
    else:
        raise ImproperlyConfigured(f"{where}: unsupported requirement {requirement!r}.")

    code, minimum = items[0]
    definition = registry.get_definition(code)  # unknown code: raises, never denies quietly
    if definition.kind == registry.BOOLEAN and minimum is not None:
        raise ImproperlyConfigured(f"{where}: {code} is boolean; it takes no minimum.")
    if definition.kind == registry.CHOICE and minimum not in definition.choices:
        raise ImproperlyConfigured(
            f"{where}: {code} needs a minimum from {list(definition.choices)}."
        )
    return items


def requirement_for(request, view):
    """
    The normalized requirement list for this request, or None when DRF will
    answer 405 itself (the view has no handler for the method).
    """
    declared = getattr(view, "permission_required", None)
    if declared is None:
        raise ImproperlyConfigured(
            f"{type(view).__name__} must declare permission_required "
            "(use MEMBER_ONLY if any active member may use it)."
        )
    method = request.method.lower()
    if method == "options":
        return []  # membership only; metadata is disabled on company views
    if method == "head":
        method = "get"

    if not isinstance(declared, Mapping):
        return normalize(declared)

    action_map = getattr(view, "action_map", None)
    if action_map is not None:  # a viewset
        key = getattr(view, "action", None)
        if key is None:
            return None  # method not routed: DRF answers 405
    else:
        if not hasattr(view, method):
            return None
        key = method
    if key not in declared:
        raise ImproperlyConfigured(
            f"{type(view).__name__}.permission_required has no entry for {key!r}."
        )
    return normalize(declared[key], f"permission_required[{key!r}]")


def effective_permissions(request, tenant):
    """Effective permissions for this request, computed once per request only."""
    memo = getattr(request, _EFFECTIVE_ATTR, None)
    if memo is not None and memo[0] == tenant.membership.pk:
        return memo[1]
    effective = resolver.get_effective(tenant.membership)
    setattr(request, _EFFECTIVE_ATTR, (tenant.membership.pk, effective))
    return effective


class HasCompanyPermission(BasePermission):
    message = "You do not have permission to perform this action."  # generic: names nothing

    def has_permission(self, request, view):
        tenant = get_tenant(request, view)  # membership first: strangers get 404, not 403
        required = requirement_for(request, view)
        if required is None or not required:
            return True
        effective = effective_permissions(request, tenant)
        return all(effective.allows(code, minimum) for code, minimum in required)
