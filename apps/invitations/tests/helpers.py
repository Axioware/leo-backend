from apps.access.actors import Actor
from apps.invitations import services


def api(ivt, who):
    return Actor.api(ivt[who])


def invite(ivt, who="admin", email="newbie@example.com", **kwargs):
    return services.create_invitation(api(ivt, who), ivt["c1"].pk, email, **kwargs)


def refused(call, error=Exception):
    try:
        call()
    except error as exc:
        return getattr(exc, "code", None)
    raise AssertionError("expected a refusal")


def emailed(result_or_invitation):
    """
    A known raw EMAILED-link token for an invitation (the real one only ever goes to the
    mailbox): its digest replaces the stored one, exactly as a fresh emailed link would.
    """
    from apps.invitations import tokens
    from apps.invitations.models import Invitation

    invitation = getattr(result_or_invitation, "invitation", result_or_invitation)
    raw, digest = tokens.new_token()
    Invitation.objects.filter(pk=invitation.pk).update(email_token_digest=digest)
    return raw
