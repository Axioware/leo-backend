import uuid

import pytest
from django.db import IntegrityError, transaction

from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AppendOnlyViolation, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role
from apps.teams import services
from apps.teams.models import Team, TeamChangeLog, TeamMembership

from .helpers import SYSTEM, log_kinds, members_of, team_of

pytestmark = pytest.mark.django_db


def api(people, who):
    return Actor.api(people[who])


def code_of(exc_info):
    return exc_info.value.code


def refused(call, error=AccessValidationError):
    with pytest.raises(error) as exc:
        call()
    return code_of(exc)


def nothing_written():
    return not (Team.objects.exists() or TeamMembership.objects.exists() or TeamChangeLog.objects.exists())


# --- who may manage teams ------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "grantee"])
def test_an_admin_and_a_granted_user_can_create_a_team(people, who):
    team = services.create_team(api(people, who), people["c1"], "  Pod A ", [people["user"]])
    assert (team.name, team.company_id, team.created_by_id) == ("Pod A", people["c1"].pk, people[who].pk)
    link = TeamMembership.objects.get(team=team)
    assert (link.company_id, link.membership_id, link.added_by_id) == (
        people["c1"].pk, people["user"].pk, people[who].pk,
    )
    assert log_kinds(team.pk) == ["created", "member_added"]


# "manager" holds team.manage_access only: access management is not team management.
@pytest.mark.parametrize("who", ["user", "ro", "manager"])
def test_others_cannot_create_a_team(people, who):
    call = lambda: services.create_team(api(people, who), people["c1"], "Pod", [people["user"]])
    assert refused(call, AccessDenied) == "not_authorized"
    assert nothing_written()


def test_the_manager_job_role_grants_nothing(people):
    role = JobRole.objects.create(company=people["c1"], name="Manager", slug="manager")
    assign_job_role(people["user"], role)
    call = lambda: services.create_team(api(people, "user"), people["c1"], "Pod", [people["user"]])
    assert refused(call, AccessDenied) == "not_authorized"


def test_read_only_cannot_manage_teams_even_with_a_stored_grant(people):
    change_access_level(SYSTEM, people["grantee"], "read_only")  # the grant is retained
    call = lambda: services.create_team(api(people, "grantee"), people["c1"], "P", [people["user"]])
    assert refused(call, AccessDenied) == "not_authorized"


@pytest.mark.parametrize("operation", ["rename", "delete", "add", "remove", "list", "unassigned"])
def test_every_operation_needs_the_permission(people, operation):
    team = team_of(people, "user", "ro")
    actor = api(people, "user")
    calls = {
        "rename": lambda: services.rename_team(actor, team, "X"),
        "delete": lambda: services.delete_team(actor, team),
        "add": lambda: services.add_member(actor, team, people["admin"]),
        "remove": lambda: services.remove_member(actor, team, people["ro"]),
        "list": lambda: services.list_team_members(actor, team),
        "unassigned": lambda: services.list_unassigned_members(actor, people["c1"]),
    }
    assert refused(calls[operation], AccessDenied) == "not_authorized"
    team.refresh_from_db()
    assert team.name == "Pod A" and members_of(team) == {people["user"].pk, people["ro"].pk}


def test_an_inactive_actor_and_an_operator_actor_are_refused(people):
    for who, code in [("removed", "actor_inactive"), ("pending", "actor_inactive")]:
        call = lambda: services.create_team(api(people, who), people["c1"], "P", [people["user"]])
        assert refused(call, AccessDenied) == code
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    call = lambda: services.create_team(Actor.django_admin(operator), people["c1"], "P", [people["user"]])
    assert refused(call, AccessDenied) == "not_authorized"


# --- granting the permission ---------------------------------------------------


def test_only_an_admin_can_grant_the_teams_permission(people):
    grant = OverrideSpec("team.teams", "grant")
    # A non-Admin manager may not, even while holding team.teams themselves.
    set_permission_override(SYSTEM, people["manager"], grant)
    call = lambda: set_permission_override(api(people, "manager"), people["user"], grant)
    assert refused(call, AccessDenied) == "only_admin_grants"
    # Not even to someone whose values are all off (pending).
    call = lambda: set_permission_override(api(people, "manager"), people["pending"], grant)
    assert refused(call, AccessDenied) == "only_admin_grants"
    assert not MembershipPermission.objects.filter(
        membership__in=[people["user"], people["pending"]]
    ).exists()
    assert set_permission_override(api(people, "admin"), people["user"], grant).changed


def test_a_manager_can_still_take_the_grant_away_and_edit_around_it(people):
    set_permission_override(SYSTEM, people["manager"], OverrideSpec("support.use", "deny"))
    deny = OverrideSpec("team.teams", "deny")
    assert set_permission_override(api(people, "manager"), people["grantee"], deny).changed


def test_nobody_grants_themselves_the_permission(people):
    grant = OverrideSpec("team.teams", "grant")
    for who in ("manager", "admin"):
        call = lambda: set_permission_override(api(people, who), people[who], grant)
        assert refused(call, AccessDenied) == "cannot_edit_self"
    call = lambda: set_permission_override(api(people, "user"), people["user"], grant)
    assert refused(call, AccessDenied) == "cannot_edit_self"


# --- creation rules ------------------------------------------------------------


@pytest.mark.parametrize(
    "name, members, code",
    [
        ("", ["user"], "name_required"),
        ("   ", ["user"], "name_required"),
        ("x" * 101, ["user"], "name_too_long"),
        ("Pod", [], "members_required"),
        ("Pod", ["user", "user"], "duplicate_member"),
        ("Pod", ["user", "other"], "member_not_found"),  # company two
        ("Pod", ["user", "pending"], "member_not_active"),
        ("Pod", ["user", "removed"], "member_not_active"),
    ],
)
def test_invalid_creations_write_nothing(people, name, members, code):
    call = lambda: services.create_team(
        api(people, "admin"), people["c1"], name, [people[m] for m in members]
    )
    assert refused(call) == code
    assert nothing_written()


def test_an_unknown_member_and_a_foreign_one_are_indistinguishable(people):
    messages = []
    for member in (uuid.uuid4(), people["other"].pk):
        with pytest.raises(AccessValidationError) as exc:
            services.create_team(api(people, "admin"), people["c1"], "Pod", [member])
        messages.append((exc.value.code, exc.value.messages))
    assert messages[0] == messages[1]


def test_members_of_any_job_role_or_access_level_and_a_one_shot_iterable(people):
    team = services.create_team(
        SYSTEM, people["c1"], "Pod", (people[n] for n in ("admin", "user", "ro"))
    )
    assert members_of(team) == {people[n].pk for n in ("admin", "user", "ro")}
    assert team.created_by_id is None


def test_creation_rolls_back_as_one(people, monkeypatch):
    real, calls = services._link, []

    def fail_on_second(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return real(*args)

    monkeypatch.setattr(services, "_link", fail_on_second)
    with pytest.raises(RuntimeError):
        team_of(people, "user", "ro")
    assert nothing_written()


def test_duplicate_names_are_allowed(people):
    first, second = team_of(people, "user"), team_of(people, "user")
    assert first.pk != second.pk and first.name == second.name


# --- membership ----------------------------------------------------------------


def test_a_person_can_be_on_several_teams_but_once_on_each(people):
    a, b = team_of(people, "user", name="A"), team_of(people, "ro", name="B")
    services.add_member(api(people, "admin"), b, people["user"])
    assert people["user"].pk in members_of(a) and people["user"].pk in members_of(b)
    call = lambda: services.add_member(api(people, "admin"), b, people["user"])
    assert refused(call) == "already_member"


@pytest.mark.parametrize(
    "who, code",
    [("other", "member_not_found"), ("pending", "member_not_active"), ("removed", "member_not_active")],
)
def test_only_active_members_of_the_company_can_be_added(people, who, code):
    team = team_of(people, "user")
    assert refused(lambda: services.add_member(api(people, "admin"), team, people[who])) == code
    assert members_of(team) == {people["user"].pk}


def test_removing_a_member_keeps_the_company_membership_untouched(people):
    team = team_of(people, "user", "ro")
    before = CompanyMembership.objects.filter(pk=people["ro"].pk).values().get()
    services.remove_member(api(people, "grantee"), team, people["ro"])
    assert members_of(team) == {people["user"].pk}
    assert CompanyMembership.objects.filter(pk=people["ro"].pk).values().get() == before
    entry = TeamChangeLog.objects.get(team_id=team.pk, kind="member_removed")
    assert (entry.actor_id, entry.membership_id, entry.source) == (
        people["grantee"].pk, people["ro"].pk, "api",
    )


def test_the_last_member_cannot_be_removed(people):
    team = team_of(people, "user")
    call = lambda: services.remove_member(api(people, "admin"), team, people["user"])
    assert refused(call) == "last_member"
    assert members_of(team) == {people["user"].pk}


def test_removing_someone_who_is_not_on_the_team(people):
    team = team_of(people, "user", "ro")
    call = lambda: services.remove_member(api(people, "admin"), team, people["admin"])
    assert refused(call) == "not_a_member"


# --- rename, delete, listing ---------------------------------------------------


def test_rename(people):
    team = team_of(people, "user")
    assert services.rename_team(api(people, "admin"), team, " Pod B ").name == "Pod B"
    services.rename_team(api(people, "admin"), team, "Pod B")  # no-op: not logged
    entry = TeamChangeLog.objects.get(team_id=team.pk, kind="renamed")
    assert (entry.old_value, entry.new_value) == ("Pod A", "Pod B")
    assert refused(lambda: services.rename_team(api(people, "admin"), team, " ")) == "name_required"


def test_delete_removes_the_team_and_its_links_only(people):
    team = team_of(people, "user", "ro")
    other = team_of(people, "user", name="Other")
    role = JobRole.objects.create(company=people["c1"], name="Sales", slug="sales")
    assign_job_role(people["user"], role)

    def untouched():
        return [
            list(model.objects.order_by("pk").values())
            for model in (User, CompanyMembership, JobRole, MembershipPermission)
        ]

    before = untouched()
    services.delete_team(api(people, "admin"), team)
    assert not Team.objects.filter(pk=team.pk).exists()
    assert members_of(team) == set() and members_of(other) == {people["user"].pk}
    assert untouched() == before
    assert "deleted" in log_kinds(team.pk)  # the audit outlives the team
    assert refused(lambda: services.delete_team(api(people, "admin"), team)) == "team_not_found"


def test_team_models_own_nothing_else():
    """Deleting a team can only ever reach its links: nothing else points at it."""
    assert [r.related_model for r in Team._meta.related_objects] == [TeamMembership]


def test_listing_members_and_the_unassigned(people):
    team = team_of(people, "user", "ro")
    listed = services.list_team_members(api(people, "admin"), team)
    assert {link.membership_id for link in listed} == {people["user"].pk, people["ro"].pk}
    unassigned = services.list_unassigned_members(api(people, "admin"), people["c1"])
    assert {m.pk for m in unassigned} == {
        people[n].pk for n in ("admin", "admin2", "manager", "grantee")
    }  # not pending, removed, on a team, or of another company


# --- company isolation ---------------------------------------------------------


@pytest.mark.parametrize("operation", ["rename", "delete", "add", "remove", "list"])
def test_another_companys_team_looks_absent(people, operation):
    foreign = team_of(people, "other", company="c2")
    actor = api(people, "admin")
    calls = {
        "rename": lambda: services.rename_team(actor, foreign, "X"),
        "delete": lambda: services.delete_team(actor, foreign),
        "add": lambda: services.add_member(actor, foreign, people["user"]),
        "remove": lambda: services.remove_member(actor, foreign, people["other"]),
        "list": lambda: services.list_team_members(actor, foreign),
    }
    assert refused(calls[operation]) == "team_not_found"
    assert members_of(foreign) == {people["other"].pk}


def test_an_actor_cannot_work_in_another_company(people):
    call = lambda: services.create_team(api(people, "admin"), people["c2"], "P", [people["other"]])
    assert refused(call, AccessDenied) == "cross_company"
    call = lambda: services.list_unassigned_members(api(people, "admin"), people["c2"])
    assert refused(call, AccessDenied) == "cross_company"


# --- leaving the company -------------------------------------------------------


def test_removal_from_the_company_drops_the_links_and_may_empty_a_team(people):
    alone = team_of(people, "user", name="Alone")
    shared = team_of(people, "user", "ro", name="Shared")
    set_membership_status(api(people, "admin"), people["user"], "removed")
    assert members_of(alone) == set() and Team.objects.filter(pk=alone.pk).exists()
    assert members_of(shared) == {people["ro"].pk}
    entries = TeamChangeLog.objects.filter(kind="member_removed")
    assert {(e.team_id, e.actor_id, e.membership_id) for e in entries} == {
        (t.pk, people["admin"].pk, people["user"].pk) for t in (alone, shared)
    }
    set_membership_status(api(people, "admin"), people["user"], "active")
    assert people["user"].pk not in members_of(shared)  # links are not restored


@pytest.mark.parametrize("source", ["system", "django_admin"])
def test_offboarding_records_who_did_it(people, source):
    team = team_of(people, "user", "ro")
    operator = User.objects.create_superuser(email="root@example.com", password="pw-12345!x")
    actor = SYSTEM if source == "system" else Actor.django_admin(operator)
    set_membership_status(actor, people["user"], "removed")
    entry = TeamChangeLog.objects.get(team_id=team.pk, kind="member_removed")
    assert (entry.source, entry.actor_id, entry.operator_id) == (
        source, None, operator.pk if source == "django_admin" else None,
    )


def test_a_refused_or_rolled_back_removal_keeps_the_links(people):
    team = team_of(people, "user")
    with pytest.raises(AccessDenied):
        set_membership_status(api(people, "grantee"), people["user"], "removed")
    with pytest.raises(RuntimeError), transaction.atomic():
        set_membership_status(SYSTEM, people["user"], "removed")
        raise RuntimeError
    assert members_of(team) == {people["user"].pk}


# --- safety nets ---------------------------------------------------------------


def test_the_database_rejects_a_duplicate_link(people):
    team = team_of(people, "user")
    with pytest.raises(IntegrityError), transaction.atomic():
        TeamMembership.objects.create(company=people["c1"], team=team, membership=people["user"])


def test_the_change_log_is_append_only_for_the_orm(people):
    team_of(people, "user")
    entry = TeamChangeLog.objects.first()
    for call in (entry.save, entry.delete, TeamChangeLog.objects.all().delete,
                 lambda: TeamChangeLog.objects.update(new_value="x")):
        with pytest.raises(AppendOnlyViolation):
            call()


# --- switched-off accounts (Stage 11.0, F3) -------------------------------------------------------
#
# An account switched off (User.is_active false) keeps its ACTIVE membership row, but it is
# not someone anybody works with: it is not listed as unassigned and cannot be put on a team.


def switch_off(people, who):
    User.objects.filter(pk=people[who].user_id).update(is_active=False)


def test_a_switched_off_account_is_not_listed_as_unassigned(people):
    switch_off(people, "manager")
    unassigned = services.list_unassigned_members(api(people, "admin"), people["c1"])
    assert {m.pk for m in unassigned} == {people[n].pk for n in ("admin", "admin2", "grantee", "user", "ro")}


def test_switching_the_account_back_on_lists_it_again(people):
    switch_off(people, "manager")
    User.objects.filter(pk=people["manager"].user_id).update(is_active=True)
    unassigned = services.list_unassigned_members(api(people, "admin"), people["c1"])
    assert people["manager"].pk in {m.pk for m in unassigned}


def test_a_team_cannot_be_created_with_a_switched_off_account(people):
    switch_off(people, "user")
    for members in ([people["user"]], [people["ro"], people["user"]]):
        call = lambda: services.create_team(api(people, "admin"), people["c1"], "Pod A", members)
        assert refused(call) == "member_not_active"
    assert nothing_written()


def test_a_switched_off_account_cannot_be_added(people):
    team = team_of(people, "ro")
    switch_off(people, "user")
    call = lambda: services.add_member(api(people, "admin"), team, people["user"])
    assert refused(call) == "member_not_active"
    assert members_of(team) == {people["ro"].pk}
    assert log_kinds(team.pk) == ["created", "member_added"]


def test_the_system_actor_cannot_add_one_either(people):
    team = team_of(people, "ro")
    switch_off(people, "user")
    assert refused(lambda: services.add_member(SYSTEM, team, people["user"])) == "member_not_active"


def test_another_companys_switched_off_account_still_looks_absent(people):
    switch_off(people, "other")
    call = lambda: services.create_team(api(people, "admin"), people["c1"], "Pod A", [people["other"]])
    assert refused(call) == "member_not_found"


def test_a_member_switched_off_after_joining_keeps_the_link_and_can_be_taken_off(people):
    """Unchanged behaviour: deactivation does not touch team links; removal still works."""
    team = team_of(people, "ro", "user")
    switch_off(people, "user")
    listed = services.list_team_members(api(people, "admin"), team)
    assert {link.membership_id for link in listed} == {people["ro"].pk, people["user"].pk}
    services.remove_member(api(people, "admin"), team, people["user"])
    assert members_of(team) == {people["ro"].pk}
