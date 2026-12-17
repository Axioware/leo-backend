from apps.access.actors import Actor
from apps.teams import services
from apps.teams.models import TeamChangeLog, TeamMembership

SYSTEM = Actor.system()


def team_of(people, *names, name="Pod A", company="c1"):
    return services.create_team(SYSTEM, people[company], name, [people[n] for n in names])


def members_of(team):
    return set(
        TeamMembership.objects.filter(team_id=team.pk).values_list("membership_id", flat=True)
    )


def log_kinds(team_id):
    return sorted(TeamChangeLog.objects.filter(team_id=team_id).values_list("kind", flat=True))
