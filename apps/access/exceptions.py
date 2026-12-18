"""
Errors raised by the access management services. Both are Django-native so
forms, the admin and the API layer can handle them uniformly, and both carry a
stable ``code`` for clients and tests.

* AccessDenied (PermissionDenied)      -> authorization failed        (HTTP 403)
* AccessValidationError (ValidationError) -> the request is not allowed
                                          by the rules or data        (HTTP 400/409)

Codes (not exhaustive): cross_company, actor_inactive, not_authorized,
cannot_edit_self, only_admin_manages_admin, only_admin_creates_admin,
exceeds_grant_ceiling, operator_not_authorized, last_admin, target_removed,
target_not_found, invalid_access_level, invalid_status, invalid_transition,
unknown_permission, permission_not_in_catalog, permission_retired,
permission_admin_only, read_only_clamp, invalid_override_value,
duplicate_permission, admin_overrides_not_allowed, only_admin_grants,
unauthorized_pending_grant, unverifiable_pending_access, stale_approval, not_pending, not_new.
"""

from django.core.exceptions import PermissionDenied, ValidationError


class AccessDenied(PermissionDenied):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class AccessValidationError(ValidationError):
    def __init__(self, code, message=""):
        super().__init__(message or code, code=code)
