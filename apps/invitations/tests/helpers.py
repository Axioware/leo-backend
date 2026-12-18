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
