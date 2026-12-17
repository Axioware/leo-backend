import pytest

from apps.access.actors import Actor
from apps.access.services import OverrideSpec, set_permission_override
from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)


@pytest.fixture
def people(svc):  # noqa: F811
    """
    ``svc`` plus: ``grantee`` (a User holding team.teams), ``pending`` and
    ``removed`` members of company one.
    """
    c1, member = svc["c1"], svc["member"]
    svc["grantee"] = member(c1, "grantee@example.com", "user")
    set_permission_override(Actor.system(), svc["grantee"], OverrideSpec("team.teams", "grant"))
    svc["pending"] = member(c1, "pending@example.com", "user", status="pending")
    svc["removed"] = member(c1, "removed@example.com", "user", status="removed")
    return svc
