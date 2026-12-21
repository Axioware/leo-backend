"""
Sessions: login, refresh rotation, logout, and ending every session of an account.

LOGIN. Email + password; email verification is NOT consulted (invited accounts sign in without
it). Wrong password, unknown address, inactive account and an account without a usable password
are one and the same refusal (``invalid_credentials``), and Django's ``authenticate`` spends
the hashing time even for an unknown address. Failures are counted in the shared cache by a
digest of the normalized address (never the address): 5 per client+address and 20 per address
per 15 minutes, then ``too_many_attempts`` until the window ends. The counters are keyed the
same whether or not the account exists, so they reveal nothing.

REFRESH. One transaction, locks taken in the order USER row, then the OUTSTANDING TOKEN row (the
order every other writer of this module uses), so exactly one of several concurrent refreshes of
one token wins; the others see it blacklisted. Checks under the locks: the user exists and is
active, the token was issued by us for this user, it is not blacklisted, its credentials
version is current, and the session started less than ``AUTH_SESSION_MAX_DAYS`` ago. The new
pair keeps the session start. Every refusal is the same ``token_invalid``. A spent token
presented again logs a warning (user id and jti only) and revokes nothing else.

LOGOUT. Blacklists the presented refresh token; idempotent and silent for any input. Access
tokens already issued live out their 15 minutes unless the credentials version is bumped.

REVOKE ALL. ``revoke_all_sessions(user)`` bumps the credentials version (access AND refresh
tokens stop working) and blacklists every outstanding refresh token. No endpoint yet.
A password change bumps the version itself (``accounts.User.save``); the password services
then call ``blacklist_outstanding`` for the refresh tokens.
"""

import hashlib
import logging
import time

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.accounts.managers import normalize_email
from apps.accounts.models import User
from apps.common.retry import retry_on_deadlock

from . import jwt
from .exceptions import AuthError

logger = logging.getLogger("apps.authn")


class SessionError(AuthError):
    def __init__(self, code, message, retry_after=None):
        super().__init__(code, message)
        self.retry_after = retry_after


def _invalid_token():
    return SessionError("token_invalid", "This session is not valid. Sign in again.")


# --- login ----------------------------------------------------------------------------------------


def _digest(*parts):
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _failure_keys(address, client_key):
    return (
        ("authn:login-fail:ce:" + _digest(client_key, address), settings.LOGIN_FAILURES_PER_CLIENT_AND_EMAIL),
        ("authn:login-fail:e:" + _digest(address), settings.LOGIN_FAILURES_PER_EMAIL),
    )


def clear_login_failures(address, client_key=None):
    """
    Forget the failed logins of ``address`` (after a successful password reset): the
    address-wide count, and the count of ``client_key`` for it when given. Counts of other
    clients cannot be found (their keys are digests) and lapse with the window.
    """
    keys = _failure_keys(normalize_email(address), client_key or "")
    cache.delete(keys[1][0])
    if client_key:
        cache.delete(keys[0][0])


def _locked_out(keys):
    return any((cache.get(key) or 0) >= limit for key, limit in keys)


def count_in_window(key, window):
    """Add one to a counter that lapses ``window`` seconds after its first count (shared cache)."""
    cache.add(key, 0, window)
    try:
        cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, window)


def _count_failure(keys):
    for key, _ in keys:
        count_in_window(key, settings.LOGIN_FAILURE_WINDOW_SECONDS)


def login(email, password, client_key=""):
    """Returns ``{"access", "refresh"}`` or raises SessionError (invalid_credentials / too_many_attempts)."""
    address = normalize_email(email if isinstance(email, str) else "")
    keys = _failure_keys(address, client_key)
    if _locked_out(keys):
        raise SessionError(
            "too_many_attempts", "Too many failed attempts. Try again later.",
            retry_after=settings.LOGIN_FAILURE_WINDOW_SECONDS,
        )
    user = None
    if address and isinstance(password, str) and password:
        user = authenticate(username=address, password=password)
    if user is None:
        _count_failure(keys)
        raise SessionError("invalid_credentials", "The email or password is incorrect.")
    cache.delete(keys[0][0])  # a success clears this client's count, not the address-wide one
    with transaction.atomic():
        pair = jwt.new_pair(user, session_start=int(time.time()))
        update_last_login(None, user)
    return pair


# --- refresh --------------------------------------------------------------------------------------


@retry_on_deadlock
def refresh(raw):
    """Spend a refresh token and return a new ``{"access", "refresh"}``. Raises SessionError(token_invalid)."""
    payload = jwt.decode_refresh(raw)
    if payload is None:
        raise _invalid_token()
    jti, user_id = payload[api_settings.JTI_CLAIM], payload[api_settings.USER_ID_CLAIM]
    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=_uuid(user_id)).first()  # user first
        outstanding = OutstandingToken.objects.select_for_update().filter(jti=jti).first()
        if user is None or not user.is_active or outstanding is None or outstanding.user_id != user.pk:
            raise _invalid_token()
        if BlacklistedToken.objects.filter(token=outstanding).exists():
            logger.warning("a spent refresh token was presented again (user %s, token %s)", user.pk, jti)
            raise _invalid_token()
        if payload[jwt.CV_CLAIM] != user.credentials_version:
            raise _invalid_token()
        started = payload[jwt.SST_CLAIM]
        if time.time() - started > settings.AUTH_SESSION_MAX_DAYS * 86400:
            raise _invalid_token()
        BlacklistedToken.objects.create(token=outstanding)
        pair = jwt.new_pair(user, session_start=started)
    return pair


def _uuid(value):
    import uuid

    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


# --- logout and ending every session ---------------------------------------------------------------------


@retry_on_deadlock
def logout(raw):
    """Blacklist the presented refresh token. Never raises for bad input; reveals nothing."""
    payload = jwt.decode_refresh(raw)
    if payload is None:
        return
    with transaction.atomic():
        outstanding = OutstandingToken.objects.select_for_update().filter(
            jti=payload[api_settings.JTI_CLAIM]
        ).first()
        if outstanding is None:
            return
        _blacklist(outstanding)


def _blacklist(outstanding):
    try:
        with transaction.atomic():
            BlacklistedToken.objects.get_or_create(token=outstanding)
    except IntegrityError:
        pass


@retry_on_deadlock
def revoke_all_sessions(user):
    """
    End every session of ``user``: bump the credentials version (every access and refresh token
    stops working) and blacklist all outstanding refresh tokens. Returns the new version.
    """
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)  # user first, as in refresh
        User.objects.filter(pk=locked.pk).update(credentials_version=F("credentials_version") + 1)
        blacklist_outstanding(locked)
        locked.refresh_from_db(fields=["credentials_version"])
    user.credentials_version = locked.credentials_version
    return locked.credentials_version


def blacklist_outstanding(locked):
    """
    Blacklist every live refresh token of ``locked``, a user whose row the caller has already
    locked in the current transaction (lock order: user row, then token rows). Used by
    ``revoke_all_sessions`` and by password reset and change.
    """
    live = OutstandingToken.objects.select_for_update(of=("self",)).filter(
        user=locked, expires_at__gt=timezone.now(), blacklistedtoken__isnull=True
    )
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=token) for token in live], ignore_conflicts=True
    )
