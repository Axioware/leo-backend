"""
Who is performing an access change.

An Actor is an identity token, not a source of authority. The services re-read
everything they rely on (membership status and access level, the operator's
permissions) from the database inside their transaction; nothing here is
trusted because it was passed in.

Three kinds, with exactly one identity each (never both a membership and a
user for the same action):

  Actor.api(membership)        an authenticated company member (HTTP/API path)
  Actor.django_admin(user)     a platform operator working in Django admin.
                               The service records that user's ACTIVE membership
                               in the target's company as the actor when there is
                               one, otherwise the global user as ``operator``.
  Actor.system()               trusted internal code (e.g. company onboarding).

Operator authority is explicit. An ordinary Django staff user does NOT have it.
It requires an active user with ``is_staff`` AND the Django permission
``access.operate_company_access`` (superusers hold every permission). The
membership-based authorization rules and the grant ceiling are skipped for
operators and the system; every invariant (valid values, Read Only clamp,
last Admin, transitions, ...) still applies.
"""

from dataclasses import dataclass

API = "api"
DJANGO_ADMIN = "django_admin"
SYSTEM = "system"

OPERATOR_PERMISSION = "access.operate_company_access"


@dataclass(frozen=True)
class Actor:
    source: str
    membership_id: object = None
    user_id: object = None

    def __post_init__(self):
        if self.source == API:
            ok = self.membership_id is not None and self.user_id is None
        elif self.source == DJANGO_ADMIN:
            ok = self.user_id is not None and self.membership_id is None
        elif self.source == SYSTEM:
            ok = self.membership_id is None and self.user_id is None
        else:
            ok = False
        if not ok:
            raise ValueError(f"Invalid actor identity for source {self.source!r}")

    @classmethod
    def api(cls, membership):
        return cls(API, membership_id=membership.pk)

    @classmethod
    def django_admin(cls, user):
        return cls(DJANGO_ADMIN, user_id=user.pk)

    @classmethod
    def system(cls):
        return cls(SYSTEM)
