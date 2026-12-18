import pytest
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership, User

from .helpers import mirror_catalog


@pytest.fixture
def catalog(db):
    return mirror_catalog()


@pytest.fixture
def world(db, catalog):
    c1 = Company.objects.create(name="Alpha", slug="alpha")
    c2 = Company.objects.create(name="Beta", slug="beta")

    def member(company, email, level, status="active"):
        user = User.objects.create_user(email=email, password="pw-12345!x")
        # An active member was activated through the service, which sets joined_at.
        return CompanyMembership.objects.create(
            company=company, user=user, status=status, access_level=level,
            joined_at=timezone.now() if status == "active" else None,
        )

    return {
        "c1": c1, "c2": c2, "member": member, "catalog": catalog,
        "admin": member(c1, "admin@example.com", "admin"),
        "user": member(c1, "user@example.com", "user"),
        "ro": member(c1, "ro@example.com", "read_only"),
        "other": member(c2, "other@example.com", "user"),
    }


@pytest.fixture
def svc(world):
    """world plus a second Admin and a User manager holding team.manage_access."""
    from apps.access.models import MembershipPermission

    world["admin2"] = world["member"](world["c1"], "admin2@example.com", "admin")
    world["manager"] = world["member"](world["c1"], "mgr@example.com", "user")
    MembershipPermission.objects.create(
        membership=world["manager"], permission=world["catalog"]["team.manage_access"],
        effect="grant",
    )
    return world


@pytest.fixture
def roles(svc):
    """Job roles with colliding names/slugs in both companies."""
    from apps.accounts.models import JobRole

    return {
        "a_sales": JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales"),
        "a_ops": JobRole.objects.create(company=svc["c1"], name="Operations", slug="operations"),
        "b_sales": JobRole.objects.create(company=svc["c2"], name="Sales", slug="sales"),
        "b_secret": JobRole.objects.create(company=svc["c2"], name="Secret", slug="secret"),
    }


# --- Django admin ------------------------------------------------------------


@pytest.fixture
def operator(db):
    """A platform operator (superuser) with no membership anywhere."""
    return User.objects.create_superuser(email="root@example.com", password="pw-12345!x")


@pytest.fixture
def op_client(client, operator):
    client.force_login(operator)
    return client


@pytest.fixture
def injector(monkeypatch):
    """
    Wrap the two services as the admin calls them. The dry run uses calls 1..n,
    so the real run starts after it. ``inject.fail_on(n, exc)`` raises ``exc``
    instead of running call number n.
    """
    from apps.access import admin_forms

    class Injector:
        def __init__(self):
            self.calls = 0
            self.plan = {}

        def fail_on(self, n, exc):
            self.plan[n] = exc

    inj = Injector()
    real_level, real_status = admin_forms.change_access_level, admin_forms.set_membership_status

    def wrap(real):
        def call(*args, **kwargs):
            inj.calls += 1
            if inj.calls in inj.plan:
                raise inj.plan[inj.calls]
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(admin_forms, "change_access_level", wrap(real_level))
    monkeypatch.setattr(admin_forms, "set_membership_status", wrap(real_status))
    return inj
