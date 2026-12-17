"""
Job-role assignment rules (service + model/queryset guards + admin inline).

Written for pytest-django. They need a database; the project's PostgreSQL user
has no CREATEDB, so they can also be run against in-memory SQLite with
``pytest --nomigrations --ds=<settings that use sqlite>``. SQLite has no
composite foreign keys, so the database-level company check is NOT covered
here (it is verified from the SQL only).
"""

from unittest import mock

import pytest
from django.contrib.admin.sites import site
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import RequestFactory

from apps.accounts.admin import MembershipJobRoleInline
from apps.accounts.models import (
    Company,
    CompanyMembership,
    JobRole,
    MembershipJobRole,
    User,
)
from apps.accounts.services import assign_job_role, unassign_job_role

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    c1 = Company.objects.create(name="Alpha", slug="alpha")
    c2 = Company.objects.create(name="Beta", slug="beta")
    user = User.objects.create_user(email="u@example.com", password="pw-12345!x")
    return {
        "c1": c1,
        "c2": c2,
        "m": CompanyMembership.objects.create(
            company=c1, user=user, status=CompanyMembership.Status.ACTIVE
        ),
        "sales": JobRole.objects.create(company=c1, name="Sales", slug="sales"),
        "va": JobRole.objects.create(company=c1, name="VA", slug="va"),
        "other": JobRole.objects.create(company=c2, name="Sales", slug="sales"),
    }


def rejected(exc_type=ValidationError):
    """
    pytest.raises inside its own savepoint. Django's M2M manager runs
    atomic(savepoint=False), so a caught exception would otherwise leave the
    test's transaction needing a rollback.
    """
    from contextlib import contextmanager

    @contextmanager
    def cm():
        with pytest.raises(exc_type):
            with transaction.atomic():
                yield

    return cm()


def code(excinfo):
    return excinfo.value.code


def set_status(m, status):
    m.status = status
    m.save()


# --- assignment -----------------------------------------------------------

def test_assign_active_role_to_active_membership(world):
    assignment, created = assign_job_role(world["m"], world["sales"])
    assert created and assignment.company_id == world["c1"].pk
    assert list(world["m"].job_roles.all()) == [world["sales"]]


def test_duplicate_assignment_is_idempotent(world):
    first, _ = assign_job_role(world["m"], world["sales"])
    second, created = assign_job_role(world["m"], world["sales"])
    assert not created and second.pk == first.pk
    assert MembershipJobRole.objects.count() == 1


def test_duplicate_race_falls_back_to_existing_row(world):
    """Simulate losing a race: the pre-check sees nothing, the INSERT collides."""
    first, _ = assign_job_role(world["m"], world["sales"])
    from apps.accounts import services

    real = services._get_assignment
    calls = []

    def racy(membership, job_role):
        calls.append(1)
        return None if len(calls) == 1 else real(membership, job_role)

    with mock.patch.object(services, "_get_assignment", racy):
        again, created = assign_job_role(world["m"], world["sales"])
    assert not created and again.pk == first.pk
    assert MembershipJobRole.objects.count() == 1


def test_direct_duplicate_hits_unique_constraint(world):
    assign_job_role(world["m"], world["sales"])
    with pytest.raises(IntegrityError):
        MembershipJobRole.objects.create(membership=world["m"], job_role=world["sales"])


def test_cross_company_rejected(world):
    with pytest.raises(ValidationError) as e:
        assign_job_role(world["m"], world["other"])
    assert code(e) == "cross_company_job_role"
    assert MembershipJobRole.objects.count() == 0


# --- inactive roles -------------------------------------------------------

def test_inactive_role_rejected_for_new_assignment(world):
    JobRole.objects.filter(pk=world["sales"].pk).update(is_active=False)
    with pytest.raises(ValidationError) as e:
        assign_job_role(world["m"], world["sales"])
    assert code(e) == "job_role_inactive"


def test_existing_assignment_survives_role_deactivation_and_reactivation(world):
    assign_job_role(world["m"], world["sales"])
    world["sales"].is_active = False
    world["sales"].save()
    assert MembershipJobRole.objects.count() == 1
    # Already held: idempotent, not an error.
    _, created = assign_job_role(world["m"], world["sales"])
    assert not created
    # An inactive role can still be unassigned.
    assert unassign_job_role(world["m"], world["sales"]) is True
    # Reactivated: assignable again.
    world["sales"].is_active = True
    world["sales"].save()
    assert assign_job_role(world["m"], world["sales"])[1] is True


# --- removed memberships --------------------------------------------------

def test_removed_membership_rejects_new_assignment(world):
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    with pytest.raises(ValidationError) as e:
        assign_job_role(world["m"], world["sales"])
    assert code(e) == "membership_removed"


def test_history_survives_removal_and_reactivation(world):
    assign_job_role(world["m"], world["sales"])
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    assert MembershipJobRole.objects.count() == 1
    set_status(world["m"], CompanyMembership.Status.ACTIVE)
    assert MembershipJobRole.objects.count() == 1
    assert list(world["m"].job_roles.all()) == [world["sales"]]


def test_unassign_from_removed_membership_rejected(world):
    assign_job_role(world["m"], world["sales"])
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    with pytest.raises(ValidationError) as e:
        unassign_job_role(world["m"], world["sales"])
    assert code(e) == "membership_removed"
    assert MembershipJobRole.objects.count() == 1


def test_unassign_missing_assignment_returns_false(world):
    assert unassign_job_role(world["m"], world["sales"]) is False


def test_unassign_active_membership_deletes_row(world):
    assign_job_role(world["m"], world["sales"])
    assert unassign_job_role(world["m"], world["sales"]) is True
    assert MembershipJobRole.objects.count() == 0


# --- guards on the non-supported paths -----------------------------------

def test_manager_add_is_guarded(world):
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    with rejected():
        world["m"].job_roles.add(world["sales"])
    set_status(world["m"], CompanyMembership.Status.ACTIVE)
    with rejected():
        world["m"].job_roles.add(world["other"])
    JobRole.objects.filter(pk=world["va"].pk).update(is_active=False)
    with rejected():
        world["m"].job_roles.add(world["va"])
    assert MembershipJobRole.objects.count() == 0


def test_direct_create_and_bulk_create_are_guarded(world):
    with pytest.raises(ValidationError):
        MembershipJobRole.objects.create(membership=world["m"], job_role=world["other"])
    with pytest.raises(ValidationError):
        MembershipJobRole.objects.bulk_create(
            [MembershipJobRole(membership=world["m"], job_role=world["other"])]
        )
    assert MembershipJobRole.objects.count() == 0


def test_history_cannot_be_deleted_by_manager_queryset_or_instance(world):
    assign_job_role(world["m"], world["sales"])
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    for attempt in (
        lambda: world["m"].job_roles.remove(world["sales"]),
        lambda: world["m"].job_roles.clear(),
        lambda: world["m"].job_roles.set([]),
        lambda: MembershipJobRole.objects.all().delete(),
        lambda: MembershipJobRole.objects.get().delete(),
    ):
        with rejected(ProtectedError):
            attempt()
    assert MembershipJobRole.objects.count() == 1


def test_manager_remove_works_on_active_membership(world):
    assign_job_role(world["m"], world["sales"])
    world["m"].job_roles.remove(world["sales"])
    assert MembershipJobRole.objects.count() == 0


# --- admin inline ---------------------------------------------------------

def _inline():
    return MembershipJobRoleInline(CompanyMembership, site)


def _request(membership):
    request = RequestFactory().get("/")
    request._membership_for_inline = membership
    return request


def _choices(inline, membership):
    field = MembershipJobRole._meta.get_field("job_role")
    form_field = inline.formfield_for_foreignkey(field, _request(membership))
    return set(form_field.queryset)


def test_inline_offers_active_roles_of_own_company_only(world):
    JobRole.objects.filter(pk=world["va"].pk).update(is_active=False)
    assert _choices(_inline(), world["m"]) == {world["sales"]}


def test_inline_keeps_already_assigned_inactive_role_visible(world):
    assign_job_role(world["m"], world["va"])
    JobRole.objects.filter(pk=world["va"].pk).update(is_active=False)
    assert _choices(_inline(), world["m"]) == {world["sales"], world["va"]}


def test_inline_removed_membership_is_read_only(world):
    assign_job_role(world["m"], world["sales"])
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    inline, request = _inline(), _request(world["m"])
    assert not inline.has_add_permission(request, world["m"])
    assert not inline.has_delete_permission(request, world["m"])
    assert "job_role" in inline.get_readonly_fields(request, world["m"])


def test_inline_active_membership_allows_add_and_delete(world):
    inline, request = _inline(), _request(world["m"])
    request.user = User.objects.create_superuser(email="s@example.com", password="pw-12345!x")
    assert inline.has_add_permission(request, world["m"])
    assert inline.has_delete_permission(request, world["m"])
    assert "job_role" not in inline.get_readonly_fields(request, world["m"])


# --- existing assignments are immutable -----------------------------------

@pytest.fixture
def second_membership(world):
    user = User.objects.create_user(email="u2@example.com", password="pw-12345!x")
    return CompanyMembership.objects.create(
        company=world["c1"], user=user, status=CompanyMembership.Status.ACTIVE
    )


def test_cannot_repoint_assignment_to_another_membership(world, second_membership):
    assignment, _ = assign_job_role(world["m"], world["sales"])
    assignment.membership = second_membership
    with pytest.raises(ValidationError) as e:
        assignment.save()
    assert code(e) == "assignment_immutable"
    with pytest.raises(ValidationError) as e:
        assignment.full_clean()  # wraps errors into error_dict
    assert e.value.error_dict["__all__"][0].code == "assignment_immutable"


def test_cannot_repoint_assignment_to_another_job_role(world):
    assignment, _ = assign_job_role(world["m"], world["sales"])
    assignment.job_role = world["va"]
    with pytest.raises(ValidationError) as e:
        assignment.save()
    assert code(e) == "assignment_immutable"
    stored = MembershipJobRole.objects.get(pk=assignment.pk)
    assert (stored.membership_id, stored.job_role_id) == (world["m"].pk, world["sales"].pk)


def test_resaving_unchanged_assignment_is_allowed(world):
    assignment, _ = assign_job_role(world["m"], world["sales"])
    assignment.save()  # e.g. after the membership was removed: still fine
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    MembershipJobRole.objects.get().save()


@pytest.mark.parametrize("field", ["membership", "membership_id", "job_role", "job_role_id", "company"])
def test_queryset_update_cannot_repoint(world, second_membership, field):
    assign_job_role(world["m"], world["sales"])
    value = {
        "membership": second_membership,
        "membership_id": second_membership.pk,
        "job_role": world["va"],
        "job_role_id": world["va"].pk,
        "company": world["c2"],
    }[field]
    with pytest.raises(ValidationError) as e:
        MembershipJobRole.objects.all().update(**{field: value})
    assert code(e) == "assignment_immutable"


def test_bulk_update_cannot_repoint(world):
    assignment, _ = assign_job_role(world["m"], world["sales"])
    assignment.job_role = world["va"]
    with pytest.raises(ValidationError) as e:
        MembershipJobRole.objects.bulk_update([assignment], ["job_role"])
    assert code(e) == "assignment_immutable"


def test_unrelated_update_still_works(world):
    assign_job_role(world["m"], world["sales"])
    assert MembershipJobRole.objects.all().update(created_at=world["m"].created_at) == 1


# --- admin: real change-form submissions ----------------------------------

@pytest.fixture
def admin_client(client):
    admin_user = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    client.force_login(admin_user)
    return client


def _change_url(m):
    from django.urls import reverse

    return reverse("admin:accounts_companymembership_change", args=[m.pk])


def _post(client, m, *, status, new_roles=(), existing=(), delete=()):
    """
    Post the membership change form like the browser does. ``existing`` is a
    list of (assignment, job_role_to_post); ``delete`` the assignments ticked
    for deletion; ``new_roles`` the job roles added as new inline rows.
    """
    p = "job_role_assignments"
    data = {
        "status": status,
        "access_level": m.access_level,
        "joined_at_0": "",
        "joined_at_1": "",
        f"{p}-TOTAL_FORMS": len(existing) + len(new_roles),
        f"{p}-INITIAL_FORMS": len(existing),
        f"{p}-MIN_NUM_FORMS": 0,
        f"{p}-MAX_NUM_FORMS": 1000,
    }
    for i, (assignment, role) in enumerate(existing):
        data[f"{p}-{i}-id"] = str(assignment.pk)
        data[f"{p}-{i}-membership"] = str(m.pk)
        data[f"{p}-{i}-job_role"] = str(role.pk)
        if assignment in delete:
            data[f"{p}-{i}-DELETE"] = "on"
    for j, role in enumerate(new_roles, start=len(existing)):
        data[f"{p}-{j}-membership"] = str(m.pk)
        data[f"{p}-{j}-job_role"] = str(role.pk)
    return client.post(_change_url(m), data)


def test_admin_baseline_adds_role_to_active_membership(admin_client, world):
    r = _post(admin_client, world["m"], status="active", new_roles=[world["sales"]])
    assert r.status_code == 302, getattr(r, "context_data", None)
    assert list(world["m"].job_roles.all()) == [world["sales"]]


def test_admin_cannot_remove_membership_and_add_role_in_one_submission(admin_client, world):
    existing, _ = assign_job_role(world["m"], world["sales"])
    r = _post(
        admin_client, world["m"], status="removed",
        existing=[(existing, world["sales"])], new_roles=[world["va"]],
    )
    assert r.status_code == 200  # form re-rendered with errors, nothing saved
    world["m"].refresh_from_db()
    assert world["m"].status == CompanyMembership.Status.ACTIVE  # whole save rolled back
    assert list(world["m"].job_roles.all()) == [world["sales"]]  # existing untouched


def test_admin_cannot_remove_membership_and_delete_assignment_in_one_submission(admin_client, world):
    existing, _ = assign_job_role(world["m"], world["sales"])
    r = _post(
        admin_client, world["m"], status="removed",
        existing=[(existing, world["sales"])], delete=[existing],
    )
    assert r.status_code == 200
    world["m"].refresh_from_db()
    assert world["m"].status == CompanyMembership.Status.ACTIVE
    assert MembershipJobRole.objects.count() == 1


def test_admin_removal_alone_keeps_existing_assignments(admin_client, world):
    existing, _ = assign_job_role(world["m"], world["sales"])
    r = _post(admin_client, world["m"], status="removed", existing=[(existing, world["sales"])])
    assert r.status_code == 302
    world["m"].refresh_from_db()
    assert world["m"].status == CompanyMembership.Status.REMOVED
    assert MembershipJobRole.objects.filter(pk=existing.pk).exists()


def test_admin_cannot_add_role_to_already_removed_membership(admin_client, world):
    set_status(world["m"], CompanyMembership.Status.REMOVED)
    _post(admin_client, world["m"], status="removed", new_roles=[world["sales"]])
    assert MembershipJobRole.objects.count() == 0


def test_admin_cannot_change_job_role_of_existing_assignment(admin_client, world):
    existing, _ = assign_job_role(world["m"], world["sales"])
    r = _post(admin_client, world["m"], status="active", existing=[(existing, world["va"])])
    assert r.status_code == 302  # the posted role is ignored (field disabled)
    stored = MembershipJobRole.objects.get()
    assert stored.pk == existing.pk and stored.job_role_id == world["sales"].pk


def test_admin_delete_of_active_membership_assignment_uses_service(admin_client, world):
    existing, _ = assign_job_role(world["m"], world["sales"])
    r = _post(admin_client, world["m"], status="active",
              existing=[(existing, world["sales"])], delete=[existing])
    assert r.status_code == 302
    assert MembershipJobRole.objects.count() == 0
