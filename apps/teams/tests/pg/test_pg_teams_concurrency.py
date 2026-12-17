"""
Team writes against each other and against the access services, on separate
connections. The company row is the mutex: the second writer waits, then decides
from what the first one committed.
"""

import pytest

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.services import OverrideSpec, set_membership_status, set_permission_override
from apps.teams import services
from apps.teams.models import Team, TeamMembership

from ..helpers import SYSTEM, members_of, team_of

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]


def race(harness, first, first_module, second):
    """Run ``first`` up to its first log write, start ``second``, then finish both."""
    holder, gate = harness.start_paused("first", first, first_module, "_log")
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    holder.result()
    return waiter.outcome()[1]


def error_code(error):
    return None if error is None else error.code


def test_the_last_two_members_cannot_both_be_removed(harness, people):
    team = team_of(people, "user", "ro")
    admin, admin2 = Actor.api(people["admin"]), Actor.api(people["grantee"])
    error = race(
        harness,
        lambda: services.remove_member(admin, team.pk, people["user"].pk), services,
        lambda: services.remove_member(admin2, team.pk, people["ro"].pk),
    )
    assert error_code(error) == "last_member"
    assert members_of(team) == {people["ro"].pk}


def test_adding_the_same_person_twice_creates_one_link(harness, people):
    team = team_of(people, "user")
    add = lambda: services.add_member(SYSTEM, team.pk, people["ro"].pk)
    assert error_code(race(harness, add, services, add)) == "already_member"
    assert TeamMembership.objects.filter(team=team, membership=people["ro"]).count() == 1


def offboard(people):
    return set_membership_status(Actor.api(people["admin"]), people["ro"], "removed")


@pytest.mark.parametrize("write", ["add", "create"])
@pytest.mark.parametrize("first", ["team_write", "offboarding"])
def test_offboarding_never_leaves_a_removed_person_on_a_team(harness, people, write, first):
    team = team_of(people, "user")

    def team_write():
        if write == "add":
            return services.add_member(SYSTEM, team.pk, people["ro"].pk)
        return services.create_team(SYSTEM, people["c1"].pk, "New", [people["ro"].pk])

    if first == "team_write":
        error = race(harness, team_write, services, lambda: offboard(people))
        assert error is None
    else:
        error = race(harness, lambda: offboard(people), access_services, team_write)
        assert error_code(error) == "member_not_active"
    assert not TeamMembership.objects.filter(membership=people["ro"]).exists()


def test_adding_to_a_team_being_deleted(harness, people):
    team = team_of(people, "user")
    error = race(
        harness,
        lambda: services.delete_team(SYSTEM, team.pk), services,
        lambda: services.add_member(SYSTEM, team.pk, people["ro"].pk),
    )
    assert error_code(error) == "team_not_found"
    assert not Team.objects.exists() and not TeamMembership.objects.exists()


def test_a_revoked_grant_stops_a_waiting_team_write(harness, people):
    grantee = Actor.api(people["grantee"])
    error = race(
        harness,
        lambda: set_permission_override(
            SYSTEM, people["grantee"], OverrideSpec("team.teams", "deny")
        ),
        access_services,
        lambda: services.create_team(grantee, people["c1"].pk, "P", [people["user"].pk]),
    )
    assert error_code(error) == "not_authorized"
    assert not Team.objects.exists()


def test_team_writes_in_two_companies_do_not_wait_for_each_other(harness, people):
    holder, gate = harness.start_paused(
        "first", lambda: team_of(people, "user"), services, "_log"
    )
    harness.start("second", lambda: team_of(people, "other", company="c2")).result()
    assert not holder.done.is_set()
    gate.open()
    holder.result()
