"""Teams constraints as PostgreSQL enforces them, bypassing the application."""

import uuid

import pytest
from django.db import IntegrityError, connection

from apps.access.tests.pg.pg_schema import (
    fingerprint, guarded_migrate, pending_forward, planned, table_names,
)
from apps.teams.models import Team, TeamChangeLog, TeamMembership

from ..helpers import team_of

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

TEAM_TABLES = {"teams_team", "teams_teammembership", "teams_teamchangelog"}


def violation(call):
    with pytest.raises(IntegrityError) as exc:
        call()
    return exc.value.__cause__.diag.constraint_name


@pytest.fixture
def team(people):
    return team_of(people, "user")


def link(people, team, **overrides):
    values = {"company": people["c1"], "team": team, "membership": people["ro"], **overrides}
    return lambda: TeamMembership.objects.create(**values)


def entry(people, team, **overrides):
    values = {
        "company": people["c1"], "team_id": team.pk, "kind": "member_added",
        "source": "api", "actor": people["admin"], "membership": people["ro"], **overrides,
    }
    return lambda: TeamChangeLog.objects.create(**values)


def test_cross_company_references_are_rejected(people, team):
    other = people["other"]
    foreign_team = Team.objects.create(company=people["c2"], name="B")
    cases = {
        "teams_tm_company_membership_fk": link(people, team, membership=other),
        "teams_tm_company_team_fk": link(people, foreign_team),
        "teams_tm_company_added_by_fk": link(people, team, added_by=other),
        "teams_team_company_created_by_fk": lambda: Team.objects.create(
            company=people["c1"], name="X", created_by=other
        ),
        "teams_log_company_actor_fk": entry(people, team, actor=other),
        "teams_log_company_membership_fk": entry(people, team, membership=other),
    }
    for constraint, call in cases.items():
        assert violation(call) == constraint
    assert TeamMembership.objects.count() == 1


def test_unique_and_check_constraints(people, team):
    assert violation(link(people, team, membership=people["user"])) == "teams_teammembership_unique"
    assert violation(lambda: Team.objects.create(company=people["c1"], name="")) == (
        "teams_team_name_not_blank"
    )
    assert violation(entry(people, team, kind="nope", membership=None)).startswith("teams_changelog_")
    assert violation(entry(people, team, membership=None)) == "teams_changelog_member_matches_kind"
    assert violation(entry(people, team, actor=None)) == "teams_changelog_identity_valid"


@pytest.mark.parametrize(
    "statement",
    ["UPDATE teams_teamchangelog SET new_value = 'x'", "DELETE FROM teams_teamchangelog"],
)
def test_the_change_log_is_append_only_in_the_database(team, statement):
    with pytest.raises(IntegrityError, match="append-only"), connection.cursor() as cur:
        cur.execute(statement)
    assert TeamChangeLog.objects.count() == 2


def test_a_missing_team_reference_is_rejected(people, team):
    assert violation(lambda: TeamMembership.objects.create(
        company=people["c1"], team_id=uuid.uuid4(), membership=people["ro"]
    )).startswith("teams_tm")


def test_the_teams_migration_reverses_and_reapplies(transactional_db):
    baseline = fingerprint()
    others = [t for t in table_names() if t not in TEAM_TABLES]
    assert planned(("teams", None)) == [("teams.0001_initial", True)]
    try:
        guarded_migrate("teams", "zero")
        assert table_names() == others
        assert [f[0] for f in fingerprint()["functions"]] == [
            "access_accesschangelog_append_only",
            "accounts_membershipjobrolechangelog_append_only",  # Stage 11.1, not a Teams table
            "availability_availabilitychangelog_append_only",  # Stage 11.4, not a Teams table
            "deal_settings_dealtype_guard",  # D2.2c-2 Phase 1, not a Teams table
            "deals_deal_guard",  # D2.2c-2 Phase 1, not a Teams table
            "leads_append_only",  # Stage L1a, not a Teams table
        ]
    finally:
        guarded_migrate("teams")
    assert fingerprint() == baseline and pending_forward() == []
