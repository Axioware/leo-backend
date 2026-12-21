"""
Email-token services (Stage 10, step 1): issue and consume one-time tokens.

LOCKS: the user row first, then the token rows, in BOTH functions, so an issue and a
consume for the same person can never wait on each other in a cycle. No company row
is involved: nothing here belongs to a company, so the company-first rule of the
access services does not apply (and nothing here writes membership state).

Errors are ``AuthError`` with a stable code: invalid_token (unknown, malformed or the
wrong purpose: indistinguishable on purpose), token_used, token_expired,
account_inactive
(issue and consume both refuse a deactivated account).
"""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.managers import normalize_email
from apps.accounts.models import User
from apps.accounts.provisioning import clean_name, clean_timezone, provision_workspace
from apps.accounts.services import ProfileError, clean_person_name
from apps.common import tokens
from apps.common.retry import retry_on_deadlock

from . import jwt, sessions
from .exceptions import AuthError
from .models import EmailToken, PendingRegistration

Purpose = EmailToken.Purpose
logger = logging.getLogger("apps.authn")


def lifetime(purpose):
    return {
        Purpose.VERIFY_EMAIL: timedelta(hours=settings.EMAIL_VERIFICATION_LIFETIME_HOURS),
        Purpose.PASSWORD_RESET: timedelta(minutes=settings.PASSWORD_RESET_LIFETIME_MINUTES),
    }[purpose]


@dataclass(frozen=True)
class IssuedToken:
    """The raw token exists only here. Never log or store ``token``."""

    token: str = field(repr=False)
    expires_at: object
    purpose: str


def _purpose(value):
    if value not in Purpose.values:
        raise ValueError(f"unknown token purpose {value!r}")
    return Purpose(value)


@retry_on_deadlock
def issue_token(user, purpose):
    """
    A fresh token for ``user``; any live token of the same purpose is retired in the
    same transaction (a resend kills the old link). Inactive accounts get none.
    """
    purpose = _purpose(purpose)
    with transaction.atomic():
        locked = User.objects.select_for_update().filter(pk=user.pk).first()
        if locked is None or not locked.is_active:
            raise AuthError("account_inactive", "This account is not active.")
        now = timezone.now()
        EmailToken.objects.filter(user=locked, purpose=purpose, used_at__isnull=True).update(
            used_at=now
        )
        raw, digest = tokens.new_token()
        row = EmailToken.objects.create(
            user=locked, purpose=purpose, token_digest=digest, expires_at=now + lifetime(purpose)
        )
    return IssuedToken(token=raw, expires_at=row.expires_at, purpose=purpose)


@retry_on_deadlock
def consume_token(raw, purpose):
    """
    Spend a token and return its user (row-locked while the caller's transaction, if
    any, is open; the function's own transaction releases it on return). Single use: a second call finds it
    used. All or nothing with the caller's transaction: if the caller wraps this in
    ``transaction.atomic()`` and fails later, the token is not spent.
    """
    purpose = _purpose(purpose)
    invalid = AuthError("invalid_token", "This link is not valid.")
    if not tokens.well_formed(raw):
        raise invalid
    digest = tokens.digest(raw)
    found = EmailToken.objects.filter(token_digest=digest).values_list("pk", "user_id").first()
    if found is None:
        raise invalid
    token_id, user_id = found
    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=user_id).first()  # user first
        row = EmailToken.objects.select_for_update().filter(pk=token_id).first()
        if user is None or row is None or row.token_digest != digest or row.purpose != purpose:
            raise invalid
        if not user.is_active:
            raise AuthError("account_inactive", "This account is not active.")
        if row.used_at is not None:
            raise AuthError("token_used", "This link was already used.")
        if row.expires_at <= timezone.now():
            raise AuthError("token_expired", "This link has expired.")
        _spend(row)
    return user


def _spend(row):
    row.used_at = timezone.now()
    row.save(update_fields=["used_at"])


# --- email verification (Stage 10, step 2) --------------------------------------------------
#
# Verification is SEPARATE from login: nothing here, and nothing in login, makes a session
# depend on ``email_verified_at``. It only records that the owner of the address followed
# an emailed link. Invitation acceptance does not set it either (the inviter holds a
# copyable link, so possession of that token proves nothing about the mailbox).

GENERIC_RESPONSE = "If this address can receive a verification email, one is on its way."


def verification_url(token):
    base = settings.EMAIL_VERIFICATION_URL
    return f"{base}{'&' if '?' in base else '?'}{urlencode({'token': token})}"


def _send_verification_email(address, token):
    """Runs after commit. Never raises; logs the exception TYPE only (SMTP errors quote addresses)."""
    try:
        send_mail(
            subject="Verify your email address for LEO CRM",
            message=(
                "Open this link to verify your email address (it works once and expires in "
                f"{settings.EMAIL_VERIFICATION_LIFETIME_HOURS} hours):\n{verification_url(token)}\n\n"
                "If you did not expect this, you can ignore this email."
            ),
            from_email=None,
            recipient_list=[address],
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("could not send a verification email (%s)", type(exc).__name__)


def _queue_verification_email(user, issued):
    address, token = user.email, issued.token
    transaction.on_commit(lambda: _send_verification_email(address, token))


@retry_on_deadlock
def verify_email(raw):
    """Spend a verification link and record the verification. Returns the user."""
    with transaction.atomic():
        user = consume_token(raw, Purpose.VERIFY_EMAIL)
        User.objects.filter(pk=user.pk, email_verified_at__isnull=True).update(
            email_verified_at=timezone.now()
        )
    return user


def _address_budget_left(address, kind, limit=None):
    """At most N emails of one kind per address per hour, counted in the shared cache."""
    limit = settings.VERIFICATION_EMAILS_PER_ADDRESS_PER_HOUR if limit is None else limit
    key = f"authn:{kind}-mail:" + hashlib.sha256(address.encode()).hexdigest()
    cache.add(key, 0, 3600)
    try:
        return cache.incr(key) <= limit
    except ValueError:  # the key expired between add and incr
        cache.set(key, 1, 3600)
        return True


def request_verification(email):
    """
    Send a new verification link to ``email`` if it belongs to an active, unverified
    account. Returns nothing, and the caller answers the same way in every case: unknown,
    inactive, already verified and rate-limited addresses are indistinguishable.
    """
    address = normalize_email(email if isinstance(email, str) else "")
    if not address or not _address_budget_left(address, "verify"):
        return
    user = User.objects.filter(email=address, is_active=True, email_verified_at__isnull=True).first()
    if user is None:
        return
    try:
        issued = issue_token(user, Purpose.VERIFY_EMAIL)
    except AuthError:
        return
    _queue_verification_email(user, issued)


def _check_password(password, candidate):
    try:
        validate_password(password, user=candidate)
    except ValidationError as exc:
        raise AuthError("invalid_password", " ".join(exc.messages)) from None


# --- self-registration: email first, two steps (off unless SELF_REGISTRATION_ENABLED) -----------
#
# Step 1, ``request_registration(email)``: only an address and a one-time link; NO account,
# company, membership or audit entry. Step 2, ``complete_registration(token, password, ...)``:
# whoever holds the emailed link chooses the password and the workspace, and the account is
# created already verified (holding the link proves the mailbox). A stranger who asks for
# someone else's address therefore gets nothing: he cannot read the link, and nothing exists
# that he could sign in to. Implementation choice, not confirmed LEO behavior.

REGISTRATION_GENERIC = GENERIC_RESPONSE


def registration_url(token):
    base = settings.REGISTRATION_COMPLETE_URL
    return f"{base}{'&' if '?' in base else '?'}{urlencode({'token': token})}"


def _send_registration_email(address, token):
    """Runs after commit. Never raises; logs the exception TYPE only."""
    try:
        send_mail(
            subject="Finish creating your LEO CRM workspace",
            message=(
                "Open this link to choose your password and set up your workspace (it works once and "
                f"expires in {settings.REGISTRATION_LIFETIME_HOURS} hours):\n{registration_url(token)}\n\n"
                "If you did not ask for this, you can ignore this email: nothing was created."
            ),
            from_email=None,
            recipient_list=[address],
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("could not send a registration email (%s)", type(exc).__name__)


def _require_registration_enabled():
    if not settings.SELF_REGISTRATION_ENABLED:
        raise AuthError("registration_disabled", "Registration is not available.")


def _issue_pending(address, digest, now):
    """Retire the live link of ``address`` and insert the new one (inside the caller's savepoint)."""
    PendingRegistration.objects.filter(email=address, used_at__isnull=True).update(used_at=now)
    PendingRegistration.objects.create(
        email=address, token_digest=digest,
        expires_at=now + timedelta(hours=settings.REGISTRATION_LIFETIME_HOURS),
    )


def request_registration(email):
    """
    Email a one-time registration link to ``email``. Returns nothing; the caller answers
    the same way whatever happened: an address that already has an account, a rate-limited
    address and a lost race all look exactly like success, and nothing is sent or changed.

    CONCURRENCY. The insert runs in its own savepoint (``transaction.atomic()``), so losing
    the race on the one-live-link-per-address index leaves the surrounding transaction
    usable. A request first retires the previous link, then inserts its own; the loser of a
    simultaneous pair blocks on the index until the winner commits, then fails WITHOUT
    touching the winner's row, so the link in the winner's mailbox stays valid.
    """
    _require_registration_enabled()
    address = normalize_email(email if isinstance(email, str) else "")
    if not address or not _address_budget_left(address, "register"):
        return
    if User.objects.filter(email=address).exists():
        return  # nothing is created, nothing is sent: indistinguishable from success
    raw, digest = tokens.new_token()
    now = timezone.now()
    try:
        with transaction.atomic():
            _issue_pending(address, digest, now)
    except IntegrityError:  # a simultaneous request won; its link is the one in flight
        return
    transaction.on_commit(lambda: _send_registration_email(address, raw))


@dataclass(frozen=True)
class Registered:
    user: User
    company: object
    membership: object


@retry_on_deadlock
def complete_registration(raw, password, *, workspace_name, first_name="", last_name="", timezone_name="UTC"):
    """
    Spend a registration link: create the account (email already verified), then a NEW
    workspace in which it is the first Admin. All or nothing; any refusal leaves the link
    unspent. Errors: invalid_token, token_used, token_expired, account_exists,
    invalid_password, invalid_name, invalid_first_name, invalid_last_name, invalid_timezone,
    registration_disabled. Names follow the profile's rule (both optional here).
    """
    _require_registration_enabled()
    invalid = AuthError("invalid_token", "This link is not valid.")
    if not tokens.well_formed(raw):
        raise invalid
    workspace_name, timezone_name = clean_name(workspace_name), clean_timezone(timezone_name)
    first_name, last_name = _registration_names(first_name, last_name)
    digest = tokens.digest(raw)
    found = PendingRegistration.objects.filter(token_digest=digest).values_list("pk", flat=True).first()
    if found is None:
        raise invalid
    with transaction.atomic():
        row = PendingRegistration.objects.select_for_update().filter(pk=found).first()
        if row is None or row.token_digest != digest:
            raise invalid
        if row.used_at is not None:
            raise AuthError("token_used", "This link was already used.")
        if row.expires_at <= timezone.now():
            raise AuthError("token_expired", "This link has expired.")
        _check_password(password, User(email=row.email, first_name=first_name, last_name=last_name))
        try:
            with transaction.atomic():  # a savepoint: a taken address must not poison the transaction
                user = User.objects.create_user(
                    email=row.email, password=password, first_name=first_name,
                    last_name=last_name, email_verified_at=timezone.now(),
                )
        except IntegrityError:  # an account for this address appeared meanwhile (e.g. via an invitation)
            raise AuthError("account_exists", "An account with this address already exists.") from None
        workspace = provision_workspace(user, workspace_name, timezone_name)
        row.used_at = timezone.now()
        row.save(update_fields=["used_at"])
    return Registered(user=user, company=workspace.company, membership=workspace.membership)


def _registration_names(first_name, last_name):
    """The profile's name rule (Step 5), as for invitation acceptance: both optional, trimmed."""
    try:
        return (
            clean_person_name(first_name, "first_name", required=False),
            clean_person_name(last_name, "last_name", required=False),
        )
    except ProfileError as exc:
        raise AuthError(exc.code, exc.message) from None


# --- password reset and change (Stage 10, step 4) ------------------------------------------------
#
# Every password change ends every API session: ``accounts.User.save`` writes the new hash and
# ``credentials_version + 1`` in one UPDATE, whatever the path (these services, the Django admin,
# ``manage.py changepassword``). These services also blacklist the account's refresh tokens.
#
# LOCK ORDER, as everywhere in this app: the USER row, then the EMAIL TOKEN row, then the
# OUTSTANDING (refresh) TOKEN rows. Reset gets the first two from ``consume_token``; change
# locks the user row itself. Notifications are sent after commit; a mail failure changes
# nothing and logs the exception type only. Our implementation choices, not confirmed LEO
# behavior (LEO documents a 30-minute reset link).

PASSWORD_RESET_GENERIC = "If an account exists for this address, a password reset email is on its way."


def password_reset_url(token):
    base = settings.PASSWORD_RESET_URL
    return f"{base}{'&' if '?' in base else '?'}{urlencode({'token': token})}"


def _send_mail_safely(kind, subject, message, address):
    """Runs after commit. Never raises; logs the exception TYPE only (SMTP errors quote addresses)."""
    try:
        send_mail(subject=subject, message=message, from_email=None, recipient_list=[address], fail_silently=False)
    except Exception as exc:
        logger.error("could not send a %s email (%s)", kind, type(exc).__name__)


def _send_reset_email(address, token):
    _send_mail_safely(
        "password reset",
        "Reset your LEO CRM password",
        "Open this link to choose a new password (it works once and expires in "
        f"{settings.PASSWORD_RESET_LIFETIME_MINUTES} minutes):\n{password_reset_url(token)}\n\n"
        "If you did not ask for this, you can ignore this email: your password has not changed.",
        address,
    )


def _send_password_changed_email(address):
    _send_mail_safely(
        "password changed",
        "Your LEO CRM password was changed",
        "The password of your LEO CRM account was just changed, and every other signed-in session "
        "was signed out.\n\nIf this was not you, reset your password now from the sign-in page "
        "(\"Forgot password\") and contact your workspace administrator.",
        address,
    )


def request_password_reset(email):
    """
    Email a 30-minute, one-time reset link to ``email`` if it belongs to an active account.
    Returns nothing; the caller answers the same way whatever happened: unknown, inactive and
    rate-limited addresses are indistinguishable from success. A new link retires the previous.
    Accounts without a usable password get a link too: that is how their owner sets one.
    """
    address = normalize_email(email if isinstance(email, str) else "")
    if not address or not _address_budget_left(address, "reset", settings.PASSWORD_RESET_EMAILS_PER_ADDRESS_PER_HOUR):
        return
    user = User.objects.filter(email=address, is_active=True).first()
    if user is None:
        return
    try:
        issued = issue_token(user, Purpose.PASSWORD_RESET)
    except AuthError:  # deactivated meanwhile
        return
    token = issued.token
    transaction.on_commit(lambda: _send_reset_email(address, token))


@retry_on_deadlock
def reset_password(raw, new_password, client_key=None):
    """
    Spend a reset link and set the new password. All or nothing: a refused password leaves the
    link unspent. Ends every session (version bump and refresh-token blacklist), records the
    address as verified if it was not (the link proves the mailbox), clears the address's
    failed-login count and notifies the owner. Does NOT sign in. Returns the user.
    Errors: invalid_token, token_used, token_expired, account_inactive, invalid_password.
    """
    with transaction.atomic():
        user = consume_token(raw, Purpose.PASSWORD_RESET)  # locks the user row, then the token row
        _check_password(new_password, user)
        user.set_password(new_password)
        fields = ["password"]
        if user.email_verified_at is None:
            user.email_verified_at = timezone.now()
            fields.append("email_verified_at")
        user.save(update_fields=fields)  # also credentials_version + 1
        sessions.blacklist_outstanding(user)
        address = user.email
        transaction.on_commit(lambda: sessions.clear_login_failures(address, client_key))
        transaction.on_commit(lambda: _send_password_changed_email(address))
    return user


def _change_failure_key(user):
    return "authn:pwchange-fail:" + hashlib.sha256(str(user.pk).encode()).hexdigest()


@retry_on_deadlock
def change_password(user, current_password, new_password):
    """
    Change the password of a signed-in account after checking the current one. Ends every
    other session and returns a NEW token pair for the calling device (a new session).
    Wrong current passwords are counted per account: PASSWORD_CHANGE_FAILURES_PER_USER per
    window, then too_many_attempts, so a stolen access token cannot be used to guess it.
    Errors: too_many_attempts, invalid_current_password, invalid_password, account_inactive.
    """
    key, window = _change_failure_key(user), settings.PASSWORD_CHANGE_FAILURE_WINDOW_SECONDS
    if (cache.get(key) or 0) >= settings.PASSWORD_CHANGE_FAILURES_PER_USER:
        raise sessions.SessionError(
            "too_many_attempts", "Too many failed attempts. Try again later.", retry_after=window
        )
    with transaction.atomic():
        locked = User.objects.select_for_update().filter(pk=user.pk).first()  # user row first
        if locked is None or not locked.is_active:
            raise AuthError("account_inactive", "This account is not active.")
        if not isinstance(current_password, str) or not locked.check_password(current_password):
            sessions.count_in_window(key, window)
            raise AuthError("invalid_current_password", "The current password is incorrect.")
        _check_password(new_password, locked)
        locked.set_password(new_password)
        locked.save(update_fields=["password"])  # also credentials_version + 1
        sessions.blacklist_outstanding(locked)
        pair = jwt.new_pair(locked, session_start=int(timezone.now().timestamp()))
        address = locked.email
        transaction.on_commit(lambda: _send_password_changed_email(address))
    cache.delete(key)
    return pair
