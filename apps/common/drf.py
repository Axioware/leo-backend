"""
DRF tenancy: company boundary for every company-scoped endpoint.

THE RULES
  * The company id comes from the URL only (``companies/<uuid:company_id>/...``).
    Request bodies, query strings and headers are never consulted.
  * Only ACTIVE memberships get in. Non-members, pending and removed members,
    inactive users and unknown companies are all a generic 404. An active
    member of a SUSPENDED company gets 403 (code ``company_suspended``).
  * Authorization principal = the CompanyMembership, never the global User.
    Django staff/superusers get no company authority from the flag alone.
  * Everything fails closed: a misconfigured view raises ImproperlyConfigured
    (a 500) instead of answering with unscoped data.
  * No caching. ``get_tenant`` memoizes only on the request object, so one
    request performs one membership lookup; nothing survives the request and
    there is no module-level state.

Two layers are deliberately separate: company isolation (this module) and
object ownership such as "own leads only" (the future Leads phase).

This module does not know about permission codes (that is apps.access).
"""

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied
from rest_framework.permissions import BasePermission

from apps.accounts.models import Company

from .tenancy import CompanySuspended, TenantNotFound, resolve_tenant

COMPANY_KWARG = "company_id"
COMPANY_URL_PREFIX = "companies/<uuid:company_id>/"
_MEMO_ATTR = "_company_tenant_memo"


# --- tenant resolution -------------------------------------------------------


def get_tenant(request, view):
    """
    Return the TenantContext for this request, resolving it at most once.

    Raises NotAuthenticated (401), NotFound (404) or PermissionDenied (403,
    ``company_suspended``). Sets ``request.tenant``, ``request.company`` and
    ``request.membership``.
    """
    company_id = view.kwargs.get(COMPANY_KWARG)
    if company_id is None:
        raise ImproperlyConfigured(
            f"{type(view).__name__} is not routed under {COMPANY_URL_PREFIX!r}: "
            f"the URL has no {COMPANY_KWARG!r} kwarg."
        )
    memo = getattr(request, _MEMO_ATTR, None)
    if memo is not None and memo[0] == company_id:
        return memo[1]

    user = request.user
    if user is None or not user.is_authenticated:
        raise NotAuthenticated()
    try:
        tenant = resolve_tenant(user, company_id)
    except TenantNotFound:
        raise NotFound() from None
    except CompanySuspended:
        raise PermissionDenied(
            "This company is suspended.", code="company_suspended"
        ) from None

    setattr(request, _MEMO_ATTR, (company_id, tenant))
    request.tenant = tenant
    request.company = tenant.company
    request.membership = tenant.membership
    return tenant


class IsActiveCompanyMember(BasePermission):
    """Passes only for an active membership of the URL's company."""

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False  # DRF answers 401 (JWT supplies the challenge header)
        get_tenant(request, view)
        return True

    def has_object_permission(self, request, view, obj):
        """Defence in depth: the object itself must belong to the URL's company."""
        lookup = getattr(view, "company_lookup", None)
        if lookup is None:
            return True
        tenant = get_tenant(request, view)
        if company_id_of(obj, lookup) != tenant.company_id:
            raise NotFound()
        return True


# --- scoping -----------------------------------------------------------------


def validate_company_lookup(model, lookup):
    """
    Check that ``lookup`` (for example "company_id" or "membership__company_id")
    is an ORM path from ``model`` to a ForeignKey to Company. A typo, or a model
    that has no company, raises ImproperlyConfigured instead of leaving the
    queryset unfiltered.
    """
    if model is Company and lookup in {"pk", "id"}:
        return
    if not isinstance(lookup, str) or not lookup:
        raise ImproperlyConfigured("company_lookup must be a non-empty string.")
    parts = lookup.split("__")
    current = model
    for index, part in enumerate(parts):
        try:
            field = current._meta.get_field(part)
        except FieldDoesNotExist:
            raise ImproperlyConfigured(
                f"company_lookup {lookup!r}: {current.__name__} has no field {part!r}."
            ) from None
        if index == len(parts) - 1:
            if not (isinstance(field, models.ForeignKey) and field.related_model is Company):
                raise ImproperlyConfigured(
                    f"company_lookup {lookup!r} must end at a ForeignKey to Company."
                )
        else:
            if not field.is_relation or field.related_model is None:
                raise ImproperlyConfigured(
                    f"company_lookup {lookup!r}: {part!r} is not a relation."
                )
            current = field.related_model


def scope_queryset(queryset, company_id, lookup="company_id"):
    validate_company_lookup(queryset.model, lookup)
    return queryset.filter(**{lookup: company_id})


def scope(queryset, view, lookup=None):
    """
    The explicit helper for custom actions and hand-written queries::

        names = scope(JobRole.objects.all(), self).values_list("name", flat=True)

    Anything built from ``Model.objects`` inside a view bypasses the mixin's
    automatic scoping unless it goes through here.
    """
    tenant = get_tenant(view.request, view)
    lookup = lookup or getattr(view, "company_lookup", "company_id")
    return scope_queryset(queryset, tenant.company_id, lookup)


def company_id_of(obj, lookup):
    """Follow ``lookup`` on an instance; "company_id" -> obj.company_id."""
    value = obj
    try:
        for part in lookup.split("__"):
            value = getattr(value, part)
    except AttributeError:
        raise ImproperlyConfigured(
            f"Cannot read company_lookup {lookup!r} from {type(obj).__name__}."
        ) from None
    return getattr(value, "pk", value)  # a related Company instance -> its pk


class CompanyScopedQuerysetMixin:
    """
    Scopes a GenericAPIView's queryset to the URL's company.

    Scoping is applied in ``get_queryset`` AND again around ``filter_queryset``.
    ``list``, ``get_object`` (retrieve/update/destroy) all pass through
    ``filter_queryset``, so a subclass that overrides ``get_queryset`` without
    calling ``super()`` is still scoped.

    Set ``company_lookup`` when the company is reached through a relation.
    """

    company_lookup = "company_id"

    def _scoped(self, queryset):
        tenant = get_tenant(self.request, self)
        return scope_queryset(queryset, tenant.company_id, self.company_lookup)

    def get_queryset(self):
        return self._scoped(super().get_queryset())

    def filter_queryset(self, queryset):
        return self._scoped(super().filter_queryset(self._scoped(queryset)))

    def perform_create(self, serializer):
        """The company is set from the URL, never from the body."""
        tenant = get_tenant(self.request, self)
        if self.company_lookup in ("company_id", "company"):
            serializer.save(company_id=tenant.company_id)
        else:
            # Reached through a relation: the model derives its company from it.
            serializer.save()


# --- response headers --------------------------------------------------------


class NoStoreMixin:
    """
    Marks EVERY response of the view never-to-be-cached, errors included (400, 401, 403, 404,
    405, 429): ``finalize_response`` runs for normal and exception responses alike. For
    endpoints that return personal or permission data.
    """

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response


# --- serializers -------------------------------------------------------------


class CompanyScopedSerializerMixin:
    """Refuses serializers that would let a client choose the company."""

    def get_fields(self):
        fields = super().get_fields()
        for name, field in fields.items():
            source = getattr(field, "source", None) or name
            if not field.read_only and (
                name in {"company", "company_id"} or source in {"company", "company_id"}
            ):
                raise ImproperlyConfigured(
                    f"{type(self).__name__}.{name} is writable: the company is set "
                    "from the URL and must not be accepted from the request body."
                )
        return fields


class CompanyScopedRelatedField(serializers.PrimaryKeyRelatedField):
    """
    A primary-key related field whose queryset is limited to the URL's company.

    An id from another company produces exactly the same error as an id that
    does not exist, so the field cannot be used to probe other tenants.
    Primary keys only; slug variants can follow.
    """

    def __init__(self, **kwargs):
        self.company_lookup = kwargs.pop("company_lookup", "company_id")
        super().__init__(**kwargs)

    def get_queryset(self):
        queryset = super().get_queryset()
        if queryset is None:
            return None
        request = self.context.get("request")
        view = self.context.get("view")
        if request is None or view is None:
            raise ImproperlyConfigured(
                "CompanyScopedRelatedField needs 'request' and 'view' in the "
                "serializer context (use it inside a company view)."
            )
        tenant = get_tenant(request, view)
        return scope_queryset(queryset, tenant.company_id, self.company_lookup)
