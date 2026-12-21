"""
Invitation services: the only supported way to create, resend, revoke, preview
and accept invitations.

LIFECYCLE
  create    an active member holding ``team.invites`` (Admins always do) invites an
            email address with an access level, job roles and permission settings.
            Valid 48 hours. TWO links are issued (only their digests are stored):
              - the COPY link, returned ONCE (``InvitationResult.token``) so the
                inviter can copy it;
              - the EMAILED link, sent automatically to the invited address and
                never returned to anyone.
  resend    new copy and emailed links and a new 48 hours; the old links stop working.
  send-link public: anyone holding a live link of the invitation can have a fresh
            emailed link sent TO THE INVITED ADDRESS (the old emailed link dies,
            the copy link and the expiry are unchanged). Always answers the same.
  revoke    both links stop working.
  accept    turns it into an ACTIVE membership. Single use, transactional,
            serialised per invitation.

OWNERSHIP (Stage 10 Step 8, H1). Holding the copy link proves nothing about the
mailbox: the inviter has it. So the copy link can never create an account; it only
lets the owner of an EXISTING account (signed in, their email the invited one) join.
Creating the invitee's account needs the emailed link, whose possession proves the
mailbox; accepting through the emailed link also records the email as verified.
Copy-link acceptance never verifies. Invitations made before the emailed link
existed (``email_token_digest`` NULL) behave as copy-link-only until a resend or a
send-link emails one.

NO SECOND ACCESS SYSTEM. Nothing here decides who may hold what. Access level and
permission settings are applied on acceptance by the inviter, through
``apps.access.services`` (``change_access_level``, ``set_permission_overrides``),
so the grant ceiling, Admin-only rules, Read Only clamp and audit log are exactly
those of a direct change. The same calls are made once at creation, inside a
transaction that is always rolled back (``_rehearse``), so an invitation the
inviter could not apply is refused up front, with the same error, instead of
failing when it is accepted. A membership is created with the defaults (pending,
User), its starting level recorded with ``record_membership_created``, and
activated with ``set_membership_status``, which runs the Stage 8.1 first-activation
check: the inviter must still have the authority behind every increase.

LOCKS: the company row first (FOR NO KEY UPDATE), as everywhere (Stage 7.3),
then the invitation row. Every public function is run again if PostgreSQL picks
it as a deadlock victim (outside a caller's transaction).

Errors are AccessDenied (403) and AccessValidationError with a stable code:
company_not_found, company_suspended, not_authorized, actor_inactive,
cross_company, invalid_email, invalid_access_level, invalid_permissions,
job_role_not_found, already_member, duplicate_invitation, invitation_not_found,
invitation_not_pending, invitation_used, invitation_revoked, invitation_expired,
email_mismatch, login_required, account_inactive, password_required,
invalid_password, invalid_first_name, invalid_last_name, email_confirmation_required,
inviter_not_authorized, invitation_cannot_be_applied.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.contrib.auth.password_validation import validate_password
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.access import actors, registry, resolver
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    record_membership_created,
    set_membership_status,
    set_permission_overrides,
)
from apps.accounts.managers import normalize_email
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import ProfileError, assign_job_role, clean_person_name
from apps.common.retry import retry_on_deadlock

from . import tokens
from .models import Invitation, InvitationJobRole

logger = logging.getLogger("apps.invitations")

PERMISSION = "team.invites"
State = Invitation.State
Level = CompanyMembership.AccessLevel
ACTIVE = CompanyMembership.Status.ACTIVE
SYSTEM = Actor.system()
COPY, EMAILED = "copy", "emailed"  # which of an invitation's two links a token is


class NextStep:
    """What the invitee must do to accept (preview ``next_step``)."""

    SIGN_IN = "sign_in"  # an account exists for the address: sign in, then accept
    CREATE_ACCOUNT = "create_account"  # emailed link, no account: choose a password
    CONFIRM_EMAIL = "confirm_email"  # copy link, no account: have the link emailed first


@dataclass(frozen=True)
class InvitationResult:
    """The invitation and the raw token (only here). Never log or store ``token``."""

    invitation: Invitation
    token: str = field(repr=False)

    @property
    def link(self):
        return accept_url(self.token)


@dataclass(frozen=True)
class Preview:
    company_name: str
    email: str
    access_level: str
    expires_at: object
    user_exists: bool
    next_step: str


def lifetime():
    return timedelta(hours=settings.INVITATION_LIFETIME_HOURS)


def accept_url(token):
    """The link the invitee opens (a page of the frontend, which posts the token back)."""
    base = settings.INVITATION_ACCEPT_URL
    return f"{base}{'&' if '?' in base else '?'}{urlencode({'token': token})}"


# --- input ------------------------------------------------------------------------


def _email(value):
    email = normalize_email(value if isinstance(value, str) else "")
    try:
        validate_email(email)
    except ValidationError:
        raise AccessValidationError("invalid_email", "Enter a valid email address.") from None
    return email


def _level(value):
    if value not in Level.values:
        raise AccessValidationError("invalid_access_level", "Unknown access level.")
    return value


def _specs(permissions):
    """[{"code", "effect", "value"}] -> [OverrideSpec]. Codes are validated by the access services."""
    specs, seen = [], set()
    for item in permissions or []:
        if not isinstance(item, dict) or not isinstance(item.get("code"), str):
            raise AccessValidationError("invalid_permissions", "Each permission needs a code.")
        effect, value = item.get("effect"), item.get("value", "")
        if effect not in ("grant", "deny") or not isinstance(value, str):
            raise AccessValidationError("invalid_permissions", "Invalid permission setting.")
        if item["code"] in seen:
            raise AccessValidationError("invalid_permissions", f"{item['code']} is listed twice.")
        seen.add(item["code"])
        specs.append(OverrideSpec(item["code"], effect, value))
    return specs


def _stored(specs):
    return [{"code": s.code, "effect": s.effect, "value": s.value} for s in specs]


# --- authorization ----------------------------------------------------------------


def _lock_company(company_id):
    company = Company.objects.select_for_update(no_key=True).filter(pk=company_id).first()
    if company is None:
        raise AccessValidationError("company_not_found", "No such company.")
    return company


def _authorize(actor, company):
    """The acting membership (locked): active, in this company, holding team.invites."""
    if not isinstance(actor, actors.Actor):
        raise TypeError("actor must be an apps.access.actors.Actor")
    if actor.source != actors.API:
        raise AccessDenied("not_authorized", "Invitations are sent by company members.")
    membership = CompanyMembership.objects.select_for_update().filter(pk=actor.membership_id).first()
    if membership is None or membership.company_id != company.pk:
        raise AccessDenied("cross_company", "Actor and company do not match.")
    if membership.status != ACTIVE or not User.objects.filter(
        pk=membership.user_id, is_active=True
    ).exists():
        raise AccessDenied("actor_inactive", "The acting membership is not active.")
    if company.status == Company.Status.SUSPENDED:
        raise AccessDenied("company_suspended", "This company is suspended.")
    if not resolver.has_perm(membership, PERMISSION):
        raise AccessDenied("not_authorized", "You are not allowed to invite teammates.")
    return membership


# --- applying access, for real and as a rehearsal ----------------------------------


def _apply_access(inviter, membership, level, specs):
    """Exactly what an access manager would do directly. The access services judge it."""
    actor = Actor.api(inviter)
    if level != Level.USER:  # a new membership already starts at User
        change_access_level(actor, membership, level)
    if specs:
        set_permission_overrides(actor, membership, specs)


class _Rehearsal(Exception):
    pass


def _rehearse(inviter, company, level, specs):
    """
    Run ``_apply_access`` on a throwaway membership and ALWAYS roll back, so the
    real access rules answer at invitation time. Nothing survives: not the user,
    the membership nor its audit rows. The caller is already inside a transaction.
    """
    if level == Level.USER and not specs:
        return  # nothing to judge
    try:
        with transaction.atomic():
            ghost = User.objects.create_user(
                email=f"rehearsal-{uuid.uuid4().hex}@invitations.invalid"
            )
            member = CompanyMembership(company=company, user=ghost)  # pending, User
            member.save()
            record_membership_created(SYSTEM, member)
            _apply_access(inviter, member, level, specs)
            raise _Rehearsal
    except _Rehearsal:
        pass


# --- email ------------------------------------------------------------------------


def _send_email(invitation_id, token):
    """Runs after commit. A failure is logged (no token, no address) and never raised."""
    try:
        invitation = Invitation.objects.select_related("company", "invited_by__user").get(
            pk=invitation_id
        )
        inviter = invitation.invited_by.user
        who = inviter.get_full_name() or inviter.email
        send_mail(
            subject=f"You're invited to join {invitation.company.name} on LEO CRM",
            message=(
                f"{who} invited you to join {invitation.company.name} on LEO CRM.\n\n"
                f"Open this link to accept (it works once and expires in "
                f"{settings.INVITATION_LIFETIME_HOURS} hours):\n{accept_url(token)}\n\n"
                "If you were not expecting this, you can ignore this email."
            ),
            from_email=None,
            recipient_list=[invitation.email],
            fail_silently=False,
        )
    except Exception as exc:
        # No traceback and no message: SMTP errors quote the recipient address.
        logger.error("could not send invitation %s (%s)", invitation_id, type(exc).__name__)
        return
    Invitation.objects.filter(pk=invitation_id, state=State.PENDING).update(
        email_sent_at=timezone.now(), updated_at=timezone.now()
    )


def _email_after_commit(invitation, token):
    transaction.on_commit(lambda: _send_email(invitation.pk, token))


# --- create / resend / revoke -------------------------------------------------------


def _expire_stale(company_id, email=None):
    stale = Invitation.objects.filter(
        company_id=company_id, state=State.PENDING, expires_at__lte=timezone.now()
    )
    if email is not None:
        stale = stale.filter(email=email)
    stale.update(state=State.EXPIRED, updated_at=timezone.now())


@retry_on_deadlock
def create_invitation(actor, company_id, email, *, access_level=Level.USER, job_roles=(),
                      permissions=()):
    """
    Invite ``email``. ``job_roles`` are JobRole instances or ids; ``permissions`` is a
    list of {"code", "effect", "value"}. Returns an InvitationResult.
    """
    email, access_level, specs = _email(email), _level(access_level), _specs(permissions)
    try:
        role_ids = {uuid.UUID(str(getattr(r, "pk", r))) for r in job_roles}
    except ValueError:
        raise AccessValidationError("job_role_not_found", "Unknown or inactive job role.") from None
    with transaction.atomic():
        company = _lock_company(company_id)
        inviter = _authorize(actor, company)
        _expire_stale(company.pk, email)
        if Invitation.objects.filter(company=company, email=email, state=State.PENDING).exists():
            raise AccessValidationError(
                "duplicate_invitation", "This email already has a pending invitation."
            )
        if CompanyMembership.objects.filter(company=company, user__email=email).exists():
            raise AccessValidationError("already_member", "This person is already a member.")
        roles = list(JobRole.objects.filter(company=company, pk__in=role_ids, is_active=True))
        if len(roles) != len(role_ids):
            raise AccessValidationError("job_role_not_found", "Unknown or inactive job role.")
        _rehearse(inviter, company, access_level, specs)

        token, token_digest = tokens.new_token()  # the copy link
        email_token, email_token_digest = tokens.new_token()  # the emailed link
        invitation = Invitation.objects.create(
            company=company, email=email, invited_by=inviter, access_level=access_level,
            permissions=_stored(specs), token_digest=token_digest,
            email_token_digest=email_token_digest, expires_at=timezone.now() + lifetime(),
        )
        InvitationJobRole.objects.bulk_create(
            InvitationJobRole(company=company, invitation=invitation, job_role=role)
            for role in roles
        )
        _email_after_commit(invitation, email_token)
    return InvitationResult(invitation, token)


def _locked_invitation(actor, company_id, invitation_id):
    """Company lock, the acting member, then the invitation row. Returns all three."""
    company = _lock_company(company_id)
    member = _authorize(actor, company)
    invitation = Invitation.objects.select_for_update().filter(
        pk=invitation_id, company=company
    ).first()
    if invitation is None:  # also another company's invitation
        raise AccessValidationError("invitation_not_found", "No such invitation.")
    return company, member, invitation


@retry_on_deadlock
def resend_invitation(actor, company_id, invitation_id):
    """
    New copy and emailed links and a new 48 hours for a pending invitation; both
    old links die.

    The resender takes over the invitation: their own authority is rehearsed
    against the stored level and permissions (the access services judge it, as at
    creation) and, if it holds, they become the responsible inviter, the one
    whose authority is checked again on acceptance. A member who could not have
    sent this invitation cannot resend it, and an invitation whose inviter lost
    authority is recovered by an authorized member resending it.
    """
    with transaction.atomic():
        company, resender, invitation = _locked_invitation(actor, company_id, invitation_id)
        if invitation.state != State.PENDING:
            raise AccessValidationError("invitation_not_pending", "The invitation is not pending.")
        _rehearse(resender, company, invitation.access_level, _specs(invitation.permissions))
        invitation.invited_by = resender
        token, invitation.token_digest = tokens.new_token()
        email_token, invitation.email_token_digest = tokens.new_token()
        invitation.expires_at = timezone.now() + lifetime()
        invitation.email_sent_at = None
        invitation.save(update_fields=[
            "invited_by", "token_digest", "email_token_digest", "expires_at", "email_sent_at",
            "updated_at",
        ])
        _email_after_commit(invitation, email_token)
    return InvitationResult(invitation, token)


@retry_on_deadlock
def revoke_invitation(actor, company_id, invitation_id):
    with transaction.atomic():
        _, _, invitation = _locked_invitation(actor, company_id, invitation_id)
        if invitation.state != State.PENDING:
            raise AccessValidationError("invitation_not_pending", "The invitation is not pending.")
        revoker = CompanyMembership.objects.get(pk=actor.membership_id)
        invitation.state = State.REVOKED
        invitation.revoked_at = timezone.now()
        invitation.revoked_by = revoker
        invitation.save(update_fields=["state", "revoked_at", "revoked_by", "updated_at"])
    return invitation


def pending_invitations(company_id):
    """Outstanding invitations (Settings -> Team -> Pending Invites): pending and not expired."""
    return (
        Invitation.objects.filter(
            company_id=company_id, state=State.PENDING, expires_at__gt=timezone.now()
        )
        .select_related("invited_by__user")
        .prefetch_related("job_role_links__job_role")
    )


# --- looking up and accepting ---------------------------------------------------------


def _not_found():
    return AccessValidationError("invitation_not_found", "This invitation link is not valid.")


def _by_token(digest):
    """Invitations whose copy OR emailed link has this digest (both columns are unique)."""
    return Invitation.objects.filter(Q(token_digest=digest) | Q(email_token_digest=digest))


def _kind(invitation_token_digest, digest):
    return COPY if invitation_token_digest == digest else EMAILED


def _current_digest(invitation, kind):
    return invitation.token_digest if kind == COPY else invitation.email_token_digest


def _find(token):
    """
    (id, company id, kind) behind a raw token, or invitation_not_found. Reveals
    nothing else. ``kind`` says which of the invitation's two links it is.
    """
    if not tokens.well_formed(token):
        raise _not_found()
    digest = tokens.digest(token)
    row = _by_token(digest).values_list("pk", "company_id", "token_digest").first()
    if row is None:
        raise _not_found()
    return row[0], row[1], _kind(row[2], digest)


def _usable(invitation):
    if invitation.state == State.ACCEPTED:
        raise AccessValidationError("invitation_used", "This invitation was already used.")
    if invitation.state == State.REVOKED:
        raise AccessValidationError("invitation_revoked", "This invitation was cancelled.")
    if invitation.state == State.EXPIRED or invitation.expires_at <= timezone.now():
        raise AccessValidationError("invitation_expired", "This invitation has expired.")


def preview_invitation(token):
    """
    What the invitee sees before accepting, and what they must do next. Read only.

    ``next_step``: ``sign_in`` when the address has an account; otherwise
    ``create_account`` for the emailed link and ``confirm_email`` for the copy link
    (which cannot create an account: have the link emailed with send-link).
    """
    if not tokens.well_formed(token):
        raise _not_found()
    digest = tokens.digest(token)
    # One statement, by the digest of the token supplied: what is shown is the
    # invitation THIS token opens, even if a resend commits concurrently.
    invitation = _by_token(digest).select_related("company").first()
    if invitation is None:
        raise _not_found()
    _usable(invitation)
    user_exists = User.objects.filter(email=invitation.email).exists()
    if user_exists:
        next_step = NextStep.SIGN_IN
    elif _kind(invitation.token_digest, digest) == EMAILED:
        next_step = NextStep.CREATE_ACCOUNT
    else:
        next_step = NextStep.CONFIRM_EMAIL
    return Preview(
        company_name=invitation.company.name,
        email=invitation.email,
        access_level=invitation.access_level,
        expires_at=invitation.expires_at,
        user_exists=user_exists,
        next_step=next_step,
    )


def send_invitation_link(token):
    """
    Email a fresh emailed link to the INVITED address (never anywhere else), for a
    holder of either live link of a pending invitation: how the person who got the
    copy link proves they own the mailbox. Returns None whatever happens, so the
    caller can answer the same for every token: an unknown, dead, used, revoked or
    expired token, a suspended company, or a spent per-invitation budget, simply
    sends nothing. The previous emailed link dies; the copy link and the expiry
    are unchanged.
    """
    if not tokens.well_formed(token):
        return
    digest = tokens.digest(token)
    row = _by_token(digest).values_list("pk", "company_id", "token_digest").first()
    if row is None or not _link_budget_left(row[0]):
        return
    _send_link(row[0], row[1], _kind(row[2], digest), digest)


def _link_budget_left(invitation_id):
    """At most INVITATION_LINK_EMAILS_PER_HOUR send-link emails per invitation, in the shared cache."""
    key = "invitations:send-link:" + hashlib.sha256(str(invitation_id).encode()).hexdigest()
    cache.add(key, 0, 3600)
    try:
        return cache.incr(key) <= settings.INVITATION_LINK_EMAILS_PER_HOUR
    except ValueError:  # the key expired between add and incr
        cache.set(key, 1, 3600)
        return True


@retry_on_deadlock
def _send_link(invitation_id, company_id, kind, digest):
    with transaction.atomic():
        company = _lock_company(company_id)  # the company first, then the invitation
        invitation = Invitation.objects.select_for_update().filter(pk=invitation_id).first()
        # Re-checked under the lock: a resend or another send-link may have replaced it.
        if invitation is None or _current_digest(invitation, kind) != digest:
            return
        if invitation.state != State.PENDING or invitation.expires_at <= timezone.now():
            return
        if company.status == Company.Status.SUSPENDED:
            return
        email_token, invitation.email_token_digest = tokens.new_token()
        invitation.email_sent_at = None
        invitation.save(update_fields=["email_token_digest", "email_sent_at", "updated_at"])
        _email_after_commit(invitation, email_token)


@retry_on_deadlock
def accept_invitation(token, *, user=None, password="", first_name="", last_name=""):
    """
    Turn an invitation into an ACTIVE membership. Returns the membership.

    ``user`` is the signed-in user (existing account; their email must be the
    invited one), with either link. Without it, an address that has an account
    must sign in (``login_required``); an address that has none creates one with
    ``password``, but only through the EMAILED link (the copy link answers
    ``email_confirmation_required``). Accepting through the emailed link records
    the email as verified; the copy link never does.
    All or nothing: any failure leaves no user, membership or audit row, and the
    invitation stays as it was.
    """
    invitation_id, company_id, kind = _find(token)
    with transaction.atomic():
        company = _lock_company(company_id)  # the company first, then the invitation
        invitation = (
            Invitation.objects.select_for_update()
            .select_related("invited_by")
            .get(pk=invitation_id)
        )
        # The row was found before it was locked. A resend (or, for the emailed
        # link, a send-link) that committed in between replaced the digest of the
        # link the caller holds: it is dead.
        if _current_digest(invitation, kind) != tokens.digest(token):
            raise _not_found()
        _usable(invitation)
        if company.status == Company.Status.SUSPENDED:
            raise AccessDenied("company_suspended", "This company is suspended.")

        account = User.objects.filter(email=invitation.email).first()
        if user is not None:
            if normalize_email(user.email) != invitation.email:
                raise AccessDenied("email_mismatch", "This invitation is for a different email.")
            if not user.is_active:
                raise AccessDenied("account_inactive", "This account is not active.")
            account = User.objects.get(pk=user.pk)
        elif account is not None:
            raise AccessDenied("login_required", "Sign in to accept this invitation.")
        elif kind != EMAILED:
            # H1: the copy link is in the inviter's hands; it cannot prove the mailbox.
            raise AccessDenied(
                "email_confirmation_required",
                "Open the invitation link sent to your email to create your account.",
            )
        else:
            account = _register(invitation.email, password, first_name, last_name)

        if CompanyMembership.objects.filter(company=company, user=account).exists():
            raise AccessValidationError("already_member", "You are already a member.")
        inviter = _current_inviter(invitation, company)

        try:
            membership = CompanyMembership(company=company, user=account)  # pending, User
            membership.save()
            record_membership_created(SYSTEM, membership)
            _apply_access(inviter, membership, invitation.access_level, _specs(invitation.permissions))
            for link in invitation.job_role_links.select_related("job_role"):
                assign_job_role(membership, link.job_role)
            set_membership_status(SYSTEM, membership, "active")
        except AccessDenied as exc:
            raise AccessValidationError(
                "inviter_not_authorized",
                f"The person who sent this invitation can no longer grant it ({exc.code}).",
            ) from None
        except AccessValidationError as exc:
            raise AccessValidationError(
                "invitation_cannot_be_applied",
                f"This invitation can no longer be applied ({exc.code}).",
            ) from None
        except ValidationError as exc:  # a job role that is gone
            raise AccessValidationError(
                "invitation_cannot_be_applied",
                f"This invitation can no longer be applied ({exc.code}).",
            ) from None

        invitation.state = State.ACCEPTED
        invitation.accepted_at = timezone.now()
        invitation.membership = membership
        invitation.save(update_fields=["state", "accepted_at", "membership", "updated_at"])
        if kind == EMAILED:  # the emailed link proves the mailbox; the copy link never does
            _record_email_verified(account)
    return CompanyMembership.objects.get(pk=membership.pk)


def _record_email_verified(account):
    """
    Inside the acceptance transaction, after the company and invitation locks. The user row is
    locked last (this UPDATE): nothing that locks a user row waits for a company row, so there is
    no cycle (Step 6 creation and password changes lock the user, then only their own rows).
    An earlier verification is kept.
    """
    User.objects.filter(pk=account.pk, email_verified_at__isnull=True).update(
        email_verified_at=timezone.now()
    )


def _current_inviter(invitation, company):
    """The inviter, if they are still an active member who may invite."""
    inviter = CompanyMembership.objects.select_for_update().filter(
        pk=invitation.invited_by_id, company=company
    ).first()
    if (
        inviter is None
        or inviter.status != ACTIVE
        or not User.objects.filter(pk=inviter.user_id, is_active=True).exists()
        or not resolver.has_perm(inviter, PERMISSION)
    ):
        raise AccessValidationError(
            "inviter_not_authorized",
            "The person who sent this invitation can no longer send invitations.",
        )
    return inviter


def _register(email, password, first_name, last_name):
    try:  # the profile's name rule (Step 5), both names optional here
        first_name = clean_person_name(first_name, "first_name", required=False)
        last_name = clean_person_name(last_name, "last_name", required=False)
    except ProfileError as exc:
        raise AccessValidationError(exc.code, exc.message) from None
    if not password:
        raise AccessValidationError("password_required", "Choose a password.")
    candidate = User(email=email, first_name=first_name, last_name=last_name)
    try:
        validate_password(password, user=candidate)
    except ValidationError as exc:
        raise AccessValidationError("invalid_password", " ".join(exc.messages)) from None
    try:
        with transaction.atomic():
            return User.objects.create_user(
                email=email, password=password, first_name=first_name, last_name=last_name,
            )
    except IntegrityError:  # an account for this address appeared meanwhile
        raise AccessDenied("login_required", "Sign in to accept this invitation.") from None
