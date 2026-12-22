import inspect
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.access.models import AccessChangeLog
from apps.accounts import provisioning
from apps.accounts.models import Company, CompanyMembership, User
from apps.accounts.provisioning import ProvisioningError, provision_workspace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _catalog(catalog):  # noqa: F811  (the access services need the permission catalog)
    return catalog


@pytest.fixture
def owner(db):
    return User.objects.create_user(email="owner@example.com", password="Sufficiently-long-9")


def history(membership):
    rows = list(AccessChangeLog.objects.filter(target=membership).order_by("sequence").values_list("sequence", "kind"))
    assert [s for s, _ in rows] == list(range(1, len(rows) + 1))
    return [k for _, k in rows]


def counts():
    return Company.objects.count(), CompanyMembership.objects.count(), AccessChangeLog.objects.count()


def test_a_new_trial_company_with_its_owner_as_active_admin(owner):
    workspace = provision_workspace(owner, "  Acme   Homes ", "America/Chicago")
    company, membership = workspace.company, workspace.membership
    assert (company.name, company.slug, company.status, company.timezone) == (
        "Acme Homes", "acme-homes", "trial", "America/Chicago")
    assert (membership.company_id, membership.user_id) == (company.pk, owner.pk)
    assert (membership.status, membership.access_level) == ("active", "admin")
    assert membership.joined_at is not None


def test_the_membership_is_built_through_the_access_services(owner):
    membership = provision_workspace(owner, "Acme").membership
    assert history(membership) == ["created", "access_level", "status"]  # the usual audit trail


def test_it_always_makes_a_new_company_and_cannot_target_an_existing_one():
    parameters = inspect.signature(provision_workspace).parameters
    assert list(parameters) == ["owner", "name", "timezone", "created_by"]  # no company parameter
    assert parameters["created_by"].kind is inspect.Parameter.KEYWORD_ONLY  # step 6, never positional


def test_one_account_can_own_several_workspaces_and_stays_one_identity(owner):
    first = provision_workspace(owner, "Acme")
    second = provision_workspace(owner, "Acme")
    assert (first.company.slug, second.company.slug) == ("acme", "acme-2")
    assert CompanyMembership.objects.filter(user=owner, status="active", access_level="admin").count() == 2
    assert User.objects.filter(email="owner@example.com").count() == 1
    assert first.membership.pk != second.membership.pk


def test_other_workspaces_are_untouched(owner, svc):
    before = list(CompanyMembership.objects.filter(company=svc["c1"]).values_list("pk", "status", "access_level"))
    log = AccessChangeLog.objects.filter(company=svc["c1"]).count()
    provision_workspace(owner, "Gamma")
    assert list(CompanyMembership.objects.filter(company=svc["c1"]).values_list("pk", "status", "access_level")) == before
    assert AccessChangeLog.objects.filter(company=svc["c1"]).count() == log


@pytest.mark.parametrize("name, slug", [("Ünïcode Homes", "unicode-homes"), ("日本語", "workspace"), ("a" * 255, "a" * 56)])
def test_slugs_are_always_valid_company_slugs(owner, name, slug):
    company = provision_workspace(owner, name).company
    assert company.slug == slug and len(company.slug) <= 63
    company.full_clean()


@pytest.mark.parametrize("name", ["", "   ", None, "x" * 256])
def test_a_bad_name_is_refused_and_nothing_is_written(owner, name):
    before = counts()
    with pytest.raises(ProvisioningError) as caught:
        provision_workspace(owner, name)
    assert caught.value.code == "invalid_name" and counts() == before


def test_a_bad_timezone_is_refused(owner):
    with pytest.raises(ProvisioningError) as caught:
        provision_workspace(owner, "Acme", "Mars/Olympus")
    assert caught.value.code == "invalid_timezone" and Company.objects.count() == 0


def test_an_inactive_owner_is_refused(owner):
    User.objects.filter(pk=owner.pk).update(is_active=False)
    with pytest.raises(ProvisioningError) as caught:
        provision_workspace(owner, "Acme")
    assert caught.value.code == "owner_inactive" and counts() == (0, 0, 0)


@pytest.mark.parametrize("failing", ["change_access_level", "set_membership_status", "record_membership_created"])
def test_a_failure_at_any_step_leaves_nothing_behind(owner, monkeypatch, failing):
    def boom(*args, **kwargs):
        raise RuntimeError("step failed")

    monkeypatch.setattr(provisioning, failing, boom)
    with pytest.raises(RuntimeError):
        provision_workspace(owner, "Acme")
    assert counts() == (0, 0, 0)


# --- the operator command ---------------------------------------------------------------------------------


def run(*args):
    out = StringIO()
    call_command("create_workspace", *args, stdout=out)
    return out.getvalue()


def test_the_command_is_a_dry_run_by_default(owner):
    assert "Dry run" in run("--owner-email", "owner@example.com", "--name", "Acme")
    assert counts() == (0, 0, 0)


def test_the_command_creates_the_workspace_with_apply(owner):
    text = run("--owner-email", " Owner@Example.com ", "--name", "Acme", "--timezone", "UTC", "--apply")
    assert "acme" in text and "active/admin" in text
    assert Company.objects.get().status == "trial"


@pytest.mark.parametrize("args", [
    ["--owner-email", "nobody@example.com", "--name", "Acme"],
    ["--owner-email", "owner@example.com", "--name", " "],
    ["--owner-email", "owner@example.com", "--name", "Acme", "--timezone", "Nope/Nope"],
])
def test_the_command_refuses_bad_input_and_changes_nothing(owner, args):
    with pytest.raises(CommandError):
        run(*args, "--apply")
    assert counts() == (0, 0, 0)


def test_the_command_refuses_an_inactive_owner(owner):
    User.objects.filter(pk=owner.pk).update(is_active=False)
    with pytest.raises(CommandError):
        run("--owner-email", "owner@example.com", "--name", "Acme", "--apply")
    assert counts() == (0, 0, 0)


# --- the default job roles (Stage 11.0, F1) -----------------------------------------------------


def test_a_provisioned_company_starts_with_the_seven_default_roles_held_by_nobody(owner):
    from apps.accounts.models import JobRole, MembershipJobRole

    workspace = provision_workspace(owner, "Acme")
    assert sorted(JobRole.objects.filter(company=workspace.company).values_list("slug", "name", "is_active")) == sorted(
        (slug, name, True) for slug, name in JobRole.DEFAULT_ROLES
    )
    assert MembershipJobRole.objects.count() == 0  # not even the owner
    assert history(workspace.membership) == ["created", "access_level", "status"]  # access untouched


def test_every_provisioned_company_gets_its_own_set(owner):
    from apps.accounts.models import JobRole

    first, second = provision_workspace(owner, "Acme"), provision_workspace(owner, "Acme")
    assert JobRole.objects.filter(company=first.company).count() == 7
    assert JobRole.objects.filter(company=second.company).count() == 7


def test_the_operator_command_seeds_the_roles_too(owner):
    from apps.accounts.models import JobRole

    run("--owner-email", "owner@example.com", "--name", "Acme", "--apply")
    assert JobRole.objects.filter(company=Company.objects.get()).count() == 7


@pytest.mark.parametrize("failing", ["change_access_level", "set_membership_status", "ensure_default_job_roles"])
def test_a_failure_leaves_no_roles_behind_either(owner, monkeypatch, failing):
    from apps.accounts.models import JobRole

    def boom(*args, **kwargs):
        raise RuntimeError("step failed")

    monkeypatch.setattr(provisioning, failing, boom)
    with pytest.raises(RuntimeError):
        provision_workspace(owner, "Acme")
    assert counts() == (0, 0, 0) and JobRole.objects.count() == 0


def test_a_refused_owner_leaves_no_roles(owner):
    from apps.accounts.models import JobRole

    User.objects.filter(pk=owner.pk).update(is_active=False)
    with pytest.raises(ProvisioningError):
        provision_workspace(owner, "Acme")
    assert JobRole.objects.count() == 0
