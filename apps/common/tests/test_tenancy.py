import uuid

import pytest

from apps.accounts.models import Company, CompanyMembership, User
from apps.common.tenancy import (
    CompanySuspended,
    TenantContext,
    TenantNotFound,
    resolve_tenant,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    c1 = Company.objects.create(name="Alpha", slug="alpha")
    c2 = Company.objects.create(name="Beta", slug="beta")
    user = User.objects.create_user(email="u@example.com", password="pw-12345!x")
    member = CompanyMembership.objects.create(
        company=c1, user=user, status=CompanyMembership.Status.ACTIVE
    )
    return {"c1": c1, "c2": c2, "user": user, "member": member}


def test_active_member_resolves_to_membership_context(world):
    ctx = resolve_tenant(world["user"], world["c1"].pk)
    assert isinstance(ctx, TenantContext)
    assert ctx.membership.pk == world["member"].pk
    assert ctx.company_id == world["c1"].pk


def test_company_id_may_be_a_string(world):
    assert resolve_tenant(world["user"], str(world["c1"].pk)).company_id == world["c1"].pk


def test_member_of_other_company_only_is_not_found(world):
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], world["c2"].pk)


@pytest.mark.parametrize("status", ["pending", "removed"])
def test_pending_and_removed_members_are_not_found(world, status):
    world["member"].status = status
    world["member"].save()
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], world["c1"].pk)


@pytest.mark.parametrize("bad", ["not-a-uuid", "", None, 123])
def test_malformed_or_missing_company_id_is_not_found(world, bad):
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], bad)


def test_unknown_company_is_not_found(world):
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], uuid.uuid4())


def test_anonymous_and_none_user_are_not_found(world):
    from django.contrib.auth.models import AnonymousUser

    with pytest.raises(TenantNotFound):
        resolve_tenant(AnonymousUser(), world["c1"].pk)
    with pytest.raises(TenantNotFound):
        resolve_tenant(None, world["c1"].pk)


def test_inactive_user_is_not_found(world):
    world["user"].is_active = False
    world["user"].save()
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], world["c1"].pk)


def test_suspended_company_is_forbidden_for_active_member(world):
    world["c1"].status = Company.Status.SUSPENDED
    world["c1"].save()
    with pytest.raises(CompanySuspended):
        resolve_tenant(world["user"], world["c1"].pk)


def test_suspended_company_looks_like_not_found_to_outsiders(world):
    """A non-member must not learn that the company exists or is suspended."""
    world["c2"].status = Company.Status.SUSPENDED
    world["c2"].save()
    with pytest.raises(TenantNotFound):
        resolve_tenant(world["user"], world["c2"].pk)


def test_context_is_immutable(world):
    ctx = resolve_tenant(world["user"], world["c1"].pk)
    with pytest.raises(AttributeError):
        ctx.company = world["c2"]
