"""
Stage 11.1: job roles of another member through the actor-aware services, and their audit log.

``svc`` (apps/access/tests/conftest.py): company c1 with ``admin``, ``admin2``, ``user``, ``ro``
and ``manager`` (a User holding team.manage_access); company c2 with ``other``.
"""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.access import actors, resolver
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, AppendOnlyViolation
from apps.access.services import (
    OverrideSpec,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
)
from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.accounts.models import (
    CompanyMembership,
    JobRole,
    MembershipJobRole,
    MembershipJobRoleChangeLog,
    User,
)
from apps.accounts.services import (
    assign_job_role,
    assign_member_job_role,
    company_job_roles,
    unassign_member_job_role,
)

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
Log = MembershipJobRoleChangeLog


@pytest.fixture
def jr(svc):  # noqa: F811
    c1, c2 = svc["c1"], svc["c2"]
    svc["sales"] = JobRole.objects.create(company=c1, name="Sales", slug="sales")
    svc["ops"] = JobRole.objects.create(company=c1, name="Operations", slug="operations")
    svc["manager_role"] = JobRole.objects.create(company=c1, name="Manager", slug="manager")
    svc["old"] = JobRole.objects.create(company=c1, name="Old", slug="old", is_active=False)
    svc["foreign"] = JobRole.objects.create(company=c2, name="Sales", slug="sales")
    return svc


def api(s, who):
    return Actor.api(s[who])


def give(s, who, target, role):
    return assign_member_job_role(api(s, who) if isinstance(who, str) else who, s["c1"].pk, s[target].pk, s[role].pk)


def take(s, who, target, role):
    return unassign_member_job_role(api(s, who) if isinstance(who, str) else who, s["c1"].pk, s[target].pk, s[role].pk)


def held(member):
    return set(MembershipJobRole.objects.filter(membership=member).values_list("job_role__slug", flat=True))


def refused(call, error=AccessValidationError):
    with pytest.raises(error) as exc:
        call()
    return exc.value.code


def effective(member):
    return dict(resolver.get_effective(CompanyMembership.objects.get(pk=member.pk)).values)


def state():
    return (
        set(MembershipJobRole.objects.values_list("membership_id", "job_role_id")),
        Log.objects.count(), AccessChangeLog.objects.count(),
    )


# --- who may -------------------------------------------------------------------------------------


@pytest.mark.parametrize("who, target", [
    ("admin", "user"), ("admin", "ro"), ("admin", "admin2"), ("admin", "manager"),
    ("manager", "user"), ("manager", "ro"),
])
def test_admins_and_managers_give_roles_to_others(jr, who, target):
    member, created = give(jr, who, target, "sales")
    assert created and member.pk == jr[target].pk and held(jr[target]) == {"sales"}
    (entry,) = Log.objects.all()
    assert (entry.kind, entry.source, entry.actor_id, entry.operator_id) == ("assigned", "api", jr[who].pk, None)
    assert (entry.company_id, entry.target_id, entry.job_role_id) == (jr["c1"].pk, jr[target].pk, jr["sales"].pk)


@pytest.mark.parametrize("who, target, code", [
    ("manager", "admin", "only_admin_manages_admin"),
    ("manager", "admin2", "only_admin_manages_admin"),
    ("user", "ro", "not_authorized"),
    ("ro", "user", "not_authorized"),
    ("admin", "admin", "cannot_edit_self"),
    ("manager", "manager", "cannot_edit_self"),
    ("user", "user", "cannot_edit_self"),
])
def test_refusals(jr, who, target, code):
    before = state()
    assert refused(lambda: give(jr, who, target, "sales"), AccessDenied) == code
    assert state() == before
    assign_job_role(jr[target], jr["ops"])  # so removal has something to refuse
    before = state()
    assert refused(lambda: take(jr, who, target, "ops"), AccessDenied) == code
    assert state() == before


def test_a_manager_job_role_grants_nothing(jr):
    assign_job_role(jr["user"], jr["manager_role"])
    assert refused(lambda: give(jr, "user", "ro", "sales"), AccessDenied) == "not_authorized"


def test_a_manager_who_loses_manage_access_is_refused_at_once(jr):
    give(jr, "manager", "user", "sales")
    clear_permission_override(SYSTEM, jr["manager"], "team.manage_access")
    assert refused(lambda: give(jr, "manager", "user", "ops"), AccessDenied) == "not_authorized"


def test_a_user_granted_manage_access_may(jr):
    set_permission_override(SYSTEM, jr["user"], OverrideSpec("team.manage_access", "grant"))
    assert give(jr, "user", "ro", "sales")[1]


def test_an_actor_of_another_company_is_refused(jr):
    call = lambda: assign_member_job_role(api(jr, "other"), jr["c1"].pk, jr["user"].pk, jr["sales"].pk)
    assert refused(call, AccessDenied) == "cross_company"


def test_a_removed_or_switched_off_actor_is_refused(jr):
    set_membership_status(SYSTEM, jr["manager"], "removed")
    assert refused(lambda: give(jr, "manager", "user", "sales"), AccessDenied) == "actor_inactive"
    User.objects.filter(pk=jr["admin2"].user_id).update(is_active=False)
    assert refused(lambda: give(jr, "admin2", "user", "sales"), AccessDenied) == "actor_inactive"


def test_trusted_actors_are_recorded_with_their_identity(jr):
    give(jr, SYSTEM, "user", "sales")
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    give(jr, Actor.django_admin(operator), "user", "ops")
    rows = {(e.source, e.actor_id, e.operator_id) for e in Log.objects.all()}
    assert rows == {("system", None, None), ("django_admin", None, operator.pk)}


# --- targets and roles ---------------------------------------------------------------------------


@pytest.mark.parametrize("make", ["pending", "removed", "account_off", "other_company", "unknown"])
def test_only_active_members_of_active_accounts_here_are_targets(jr, make):
    if make == "pending":
        target = jr["member"](jr["c1"], "p@example.com", "user", status="pending").pk
    elif make == "removed":
        target = jr["member"](jr["c1"], "r@example.com", "user", status="removed").pk
    elif make == "account_off":
        User.objects.filter(pk=jr["user"].user_id).update(is_active=False)
        target = jr["user"].pk
    elif make == "other_company":
        target = jr["other"].pk
    else:
        target = uuid.uuid4()
    for call in (assign_member_job_role, unassign_member_job_role):
        assert refused(lambda: call(api(jr, "admin"), jr["c1"].pk, target, jr["sales"].pk)) == "member_not_found"


def test_the_target_check_comes_before_authorization(jr):
    """Not a member here: the same answer for somebody who could not change roles anyway."""
    call = lambda: assign_member_job_role(api(jr, "user"), jr["c1"].pk, jr["other"].pk, jr["sales"].pk)
    assert refused(call) == "member_not_found"


@pytest.mark.parametrize("role", ["foreign", "unknown"])
def test_a_role_of_another_company_or_unknown_is_not_found(jr, role):
    role_id = jr["foreign"].pk if role == "foreign" else uuid.uuid4()
    for call in (assign_member_job_role, unassign_member_job_role):
        assert refused(lambda: call(api(jr, "admin"), jr["c1"].pk, jr["user"].pk, role_id)) == "job_role_not_found"
    assert MembershipJobRole.objects.count() == 0


def test_a_deactivated_role_cannot_be_given_but_can_be_taken_away(jr):
    assert refused(lambda: give(jr, "admin", "user", "old")) == "job_role_inactive"
    assign_job_role(jr["user"], jr["sales"])
    JobRole.objects.filter(pk=jr["sales"].pk).update(is_active=False)  # deactivated later
    take(jr, "admin", "user", "sales")
    assert held(jr["user"]) == set()
    assert Log.objects.get().kind == "unassigned"


def test_giving_a_role_twice_is_a_no_op(jr):
    give(jr, "admin", "user", "sales")
    member, created = give(jr, "admin", "user", "sales")
    assert not created and held(jr["user"]) == {"sales"} and Log.objects.count() == 1


def test_a_deactivated_role_already_held_is_still_a_no_op(jr):
    assign_job_role(jr["user"], jr["sales"])
    JobRole.objects.filter(pk=jr["sales"].pk).update(is_active=False)
    assert give(jr, "admin", "user", "sales")[1] is False


def test_several_roles_one_at_a_time(jr):
    give(jr, "admin", "user", "sales")
    give(jr, "manager", "user", "ops")
    give(jr, "admin", "user", "manager_role")
    assert held(jr["user"]) == {"sales", "operations", "manager"}
    take(jr, "manager", "user", "ops")
    assert held(jr["user"]) == {"sales", "manager"}
    assert list(Log.objects.order_by("created_at").values_list("kind", flat=True)).count("assigned") == 3
    assert refused(lambda: take(jr, "admin", "user", "ops")) == "job_role_not_assigned"


def test_other_members_and_companies_are_untouched(jr):
    assign_job_role(jr["other"], jr["foreign"])
    give(jr, "admin", "user", "sales")
    assert held(jr["ro"]) == set() and held(jr["other"]) == {"sales"}


# --- job roles never touch access ----------------------------------------------------------------


def test_roles_change_no_permission_and_no_access_log(jr):
    before = {who: effective(jr[who]) for who in ("user", "manager", "admin")}
    log = AccessChangeLog.objects.count()
    for role in ("sales", "ops", "manager_role"):
        give(jr, "admin", "user", role)
    give(jr, "admin", "manager", "manager_role")
    take(jr, "admin", "user", "ops")
    assert {who: effective(jr[who]) for who in ("user", "manager", "admin")} == before
    assert AccessChangeLog.objects.count() == log
    fresh = CompanyMembership.objects.get(pk=jr["user"].pk)
    assert (fresh.status, fresh.access_level) == ("active", "user")


# --- the list ------------------------------------------------------------------------------------


def test_company_job_roles(jr):
    assert [r.slug for r in company_job_roles(jr["c1"].pk)] == ["manager", "operations", "sales"]
    assert [r.slug for r in company_job_roles(jr["c1"].pk, include_inactive=True)] == [
        "manager", "old", "operations", "sales"
    ]
    assert [r.slug for r in company_job_roles(jr["c2"].pk)] == ["sales"]


# --- the audit log -------------------------------------------------------------------------------


def test_the_log_is_append_only(jr):
    give(jr, "admin", "user", "sales")
    entry = Log.objects.get()
    with pytest.raises(AppendOnlyViolation):
        entry.save()
    with pytest.raises(AppendOnlyViolation):
        entry.delete()
    with pytest.raises(AppendOnlyViolation):
        Log.objects.update(kind="unassigned")
    with pytest.raises(AppendOnlyViolation):
        Log.objects.all().delete()
    with pytest.raises(AppendOnlyViolation):
        Log.objects.bulk_update([entry], ["kind"])
    assert Log.objects.get().kind == "assigned"


@pytest.mark.parametrize("field", ["actor", "job_role", "target"])
def test_the_log_refuses_rows_mixing_companies(jr, field):
    values = {"company": jr["c1"], "target": jr["user"], "job_role": jr["sales"], "actor": jr["admin"],
              "kind": "assigned", "source": "api"}
    values[field] = {"actor": jr["other"], "job_role": jr["foreign"], "target": jr["other"]}[field]
    with pytest.raises(ValidationError):
        Log(**values).save()


@pytest.mark.parametrize("source, actor, operator", [
    ("api", None, None), ("system", "admin", None), ("api", "admin", "op"), ("django_admin", None, None),
])
def test_the_log_enforces_one_identity(jr, source, actor, operator):
    op = User.objects.create_superuser(email="root@example.com", password="pw-12345!x") if operator else None
    with pytest.raises(IntegrityError), transaction.atomic():
        Log.objects.create(company=jr["c1"], target=jr["user"], job_role=jr["sales"], kind="assigned",
                           source=source, actor=jr[actor] if actor else None, operator=op)


def test_log_sources_mirror_the_actor_sources():
    assert set(Log.Source.values) == {actors.API, actors.DJANGO_ADMIN, actors.SYSTEM}


def test_the_log_is_view_only_in_the_admin(jr):
    from django.contrib.admin.sites import site
    from django.test import RequestFactory

    from apps.access.admin import MembershipJobRoleChangeLogAdmin

    model_admin = site._registry[Log]
    assert isinstance(model_admin, MembershipJobRoleChangeLogAdmin)
    request = RequestFactory().get("/x/")
    request.user = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    assert not (model_admin.has_add_permission(request) or model_admin.has_change_permission(request)
                or model_admin.has_delete_permission(request))
