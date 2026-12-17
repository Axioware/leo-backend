"""
The team change log writer, and the offboarding hook used by
``apps.access.services``. Kept apart from ``services`` so that access can call
it without an import cycle.
"""

from .models import TeamChangeLog, TeamMembership


def record(company_id, team_id, kind, *, source, actor=None, operator=None,
           membership_id=None, old="", new=""):
    return TeamChangeLog.objects.create(
        company_id=company_id, team_id=team_id, kind=kind, source=source,
        actor=actor, operator=operator, membership_id=membership_id,
        old_value=old, new_value=new,
    )


def unlink_membership(membership, *, source, actor=None, operator=None):
    """
    Drop every team link of a membership that is being removed from the company.
    A team may be left empty. Permission to remove the person has already been
    checked by the caller, which must hold the company lock in a transaction.
    """
    links = TeamMembership.objects.filter(
        company_id=membership.company_id, membership_id=membership.pk
    )
    team_ids = list(links.values_list("team_id", flat=True))
    if not team_ids:
        return
    links.delete()
    for team_id in team_ids:
        record(
            membership.company_id, team_id, TeamChangeLog.Kind.MEMBER_REMOVED,
            source=source, actor=actor, operator=operator, membership_id=membership.pk,
        )
