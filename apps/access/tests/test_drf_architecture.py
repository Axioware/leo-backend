"""
Every route under the company URL prefix must use the mandatory base classes
and declare permission_required for every method/action it serves, with
registered permission codes. Walks a URLconf and reports violations.
"""

from collections.abc import Mapping

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.urls import URLPattern, URLResolver, get_resolver

from apps.access import registry
from apps.access.drf_permissions import HasCompanyPermission, normalize
from apps.access.drf_views import CompanyViewMixin
from apps.common.drf import COMPANY_KWARG, IsActiveCompanyMember, validate_company_lookup

from .drf_support import BAD_URLS, GOOD_URLS

IGNORED_METHODS = {"options", "head"}


def walk(patterns, prefix=""):
    for p in patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            yield from walk(p.url_patterns, route)
        elif isinstance(p, URLPattern):
            yield route, p


def problems_for(route, pattern):
    callback = pattern.callback
    cls = getattr(callback, "cls", None)
    under_company = COMPANY_KWARG in route
    found = []
    if cls is None:
        return [f"{route}: plain function view"] if under_company else []
    is_company_view = issubclass(cls, CompanyViewMixin)
    if is_company_view and not under_company:
        return [f"{route}: company view routed without the company kwarg"]
    if not under_company:
        return []
    if not is_company_view:
        return [f"{route}: bypasses the mandatory company base classes ({cls.__name__})"]

    classes = list(cls.permission_classes)
    for required in (IsActiveCompanyMember, HasCompanyPermission):
        if not any(issubclass(c, required) for c in classes):
            found.append(f"{route}: permission_classes lacks {required.__name__}")
    declared = cls.permission_required
    if declared is None:
        return found + [f"{route}: no permission_required"]
    try:
        entries = declared.items() if isinstance(declared, Mapping) else [(None, declared)]
        for key, value in entries:
            normalize(value, f"{cls.__name__}.permission_required[{key!r}]")
    except (ImproperlyConfigured, registry.UnknownPermission) as exc:
        return found + [f"{route}: invalid permission_required ({exc})"]
    if isinstance(declared, Mapping):
        actions = getattr(callback, "actions", None)
        if actions is not None:  # viewset route: each routed action needs an entry
            needed = {a for a in actions.values()}
        else:
            needed = {
                m for m in cls.http_method_names
                if m not in IGNORED_METHODS and hasattr(cls, m)
            }
        missing = sorted(needed - set(declared))
        if missing:
            found.append(f"{route}: permission_required has no entry for {missing}")
    queryset = getattr(cls, "queryset", None)
    if queryset is not None:
        try:
            validate_company_lookup(queryset.model, cls.company_lookup)
        except ImproperlyConfigured as exc:
            found.append(f"{route}: {exc}")
    return found


def audit(urlconf):
    routes = list(walk(get_resolver(urlconf).url_patterns))
    problems = []
    for route, pattern in routes:
        problems += problems_for(route, pattern)
    return routes, problems


def test_the_good_urlconf_has_no_violations_and_is_not_vacuous():
    routes, problems = audit(GOOD_URLS)
    assert problems == []
    assert len([r for r, _ in routes if COMPANY_KWARG in r]) >= 12


@pytest.mark.parametrize(
    "fragment,expected",
    [
        ("no-declaration", "no permission_required"),
        ("unknown-code", "invalid permission_required"),
        ("bad-minimum", "invalid permission_required"),
        ("minimum-on-boolean", "invalid permission_required"),
        ("empty-list", "invalid permission_required"),
        ("stripped", "lacks HasCompanyPermission"),
        ("bare-view", "bypasses the mandatory company base classes"),
        ("bare-viewset", "bypasses the mandatory company base classes"),
        ("missing-action", "no entry for"),
        ("bad-lookup", "company_lookup"),
        ("no-company", "company_lookup"),
        ("no-company-kwarg", "without the company kwarg"),
    ],
)
def test_every_kind_of_bypass_is_detected(fragment, expected):
    _, problems = audit(BAD_URLS)
    hits = [p for p in problems if fragment in p]
    assert any(expected in p for p in hits), (fragment, hits)


def test_the_production_urlconf_has_no_violations():
    _, problems = audit("config.urls")
    assert problems == []
