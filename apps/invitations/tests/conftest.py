import pytest
from django.core.cache import cache

from apps.access.actors import Actor
from apps.access.services import OverrideSpec, set_permission_override
from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.accounts.models import JobRole


@pytest.fixture(autouse=True)
def _fresh_throttle_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def ivt(svc):  # noqa: F811
    """
    ``svc`` (admin, admin2, manager with team.manage_access, user, ro, other in company
    two) plus: ``inviter`` (a User holding only team.invites), ``mgr`` (a User holding
    team.invites and team.manage_access and leads.delete), two job roles of company
    one and one of company two.
    """
    c1, c2, member = svc["c1"], svc["c2"], svc["member"]
    system = Actor.system()
    svc["inviter"] = member(c1, "inviter@example.com", "user")
    set_permission_override(system, svc["inviter"], OverrideSpec("team.invites", "grant"))
    svc["mgr"] = member(c1, "mgr2@example.com", "user")
    for code in ("team.invites", "team.manage_access", "leads.delete"):
        set_permission_override(system, svc["mgr"], OverrideSpec(code, "grant"))
    svc["other_admin"] = member(c2, "other.admin@example.com", "admin")
    svc["sales"] = JobRole.objects.create(company=c1, name="Sales", slug="sales")
    svc["ops"] = JobRole.objects.create(company=c1, name="Operations", slug="operations")
    svc["other_role"] = JobRole.objects.create(company=c2, name="Sales", slug="sales")
    return svc
