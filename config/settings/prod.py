"""
Production settings.

Everything security-relevant is explicit. SECRET_KEY, ALLOWED_HOSTS and the
database variables have no defaults, so a misconfigured deployment fails at
startup instead of running insecurely.
"""

from .base import *  # noqa: F401,F403
from .base import env

DEBUG = False
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS")  # required, no default

# --- HTTPS / cookies ------------------------------------------------------------
SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=True)
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", default=True)
SECURE_HSTS_PRELOAD = env.bool("SECURE_HSTS_PRELOAD", default=False)
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"

# Only enable behind a proxy that sets this header and strips it from clients.
if env.bool("USE_X_FORWARDED_PROTO", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# JSON renderer only (inherited from base); no browsable API.

# API schema and Swagger UI are not public in production.
SPECTACULAR_SETTINGS = {
    **SPECTACULAR_SETTINGS,  # noqa: F405
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
}

# --- Email (Django 6.1 MAILERS): SMTP, all values from the environment -------------
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": env("EMAIL_HOST"),  # required, no default
            "port": env.int("EMAIL_PORT", default=587),
            "username": env("EMAIL_HOST_USER", default=""),
            "password": env("EMAIL_HOST_PASSWORD", default=""),
            "use_tls": env.bool("EMAIL_USE_TLS", default=True),
        },
    },
}

# --- Cache: shared, required ---------------------------------------------------------
# Throttling counters live here; per-process memory would multiply every limit by the
# number of workers. No default, and the value is validated now: a missing, empty or
# malformed REDIS_URL stops the deployment at startup instead of failing at the first
# throttled request.
from urllib.parse import urlsplit  # noqa: E402

from django.core.exceptions import ImproperlyConfigured  # noqa: E402


def _redis_url(value):
    value = (value or "").strip()
    parts = urlsplit(value)
    if parts.scheme in ("redis", "rediss"):
        valid = bool(parts.hostname)
    elif parts.scheme == "unix":
        valid = bool(parts.path) and parts.path != "/"
    else:
        valid = False
    if not valid:
        raise ImproperlyConfigured(
            "REDIS_URL must be a redis://, rediss:// or unix:// URL "
            "(for example redis://127.0.0.1:6379/1); it is missing, empty or not valid."
        )
    return value


CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": _redis_url(env("REDIS_URL")),  # required, no default
    }
}


# --- Frontend link pages: required, https, public -------------------------------------
# Every emailed token (invitation, password reset, email verification, registration) is
# sent inside a link to one of these frontend pages. The development defaults point at
# localhost; in production each must be set explicitly to an https URL on a real host, or
# the deployment stops at startup. Errors name the setting, never its value.
import ipaddress  # noqa: E402

FRONTEND_LINK_SETTINGS = (
    "INVITATION_ACCEPT_URL",
    "PASSWORD_RESET_URL",
    "EMAIL_VERIFICATION_URL",
    "REGISTRATION_COMPLETE_URL",
)


def _is_loopback_or_local(host):
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified or address.is_link_local


def _frontend_url(name, value):
    value = (value or "").strip()
    problem = None
    if not value:
        problem = "is missing or empty"
    else:
        try:
            parts = urlsplit(value)
            host = parts.hostname or ""
            parts.port  # noqa: B018  (raises ValueError on a malformed port)
        except ValueError:
            parts, host, problem = None, "", "is not a valid URL"
        if problem is None:
            if parts.scheme != "https":
                problem = "must use https"
            elif not host or any(c.isspace() for c in value):
                problem = "is not a valid URL"
            elif parts.username is not None or parts.password is not None:
                problem = "must not contain credentials"
            elif _is_loopback_or_local(host):
                problem = "must not point at localhost or a loopback address"
            elif parts.fragment:
                problem = "must not contain a fragment (#)"
    if problem:
        raise ImproperlyConfigured(
            f"{name} {problem}: set it to the https address of the frontend page in production."
        )
    return value


INVITATION_ACCEPT_URL = _frontend_url("INVITATION_ACCEPT_URL", env("INVITATION_ACCEPT_URL", default=""))
PASSWORD_RESET_URL = _frontend_url("PASSWORD_RESET_URL", env("PASSWORD_RESET_URL", default=""))
EMAIL_VERIFICATION_URL = _frontend_url("EMAIL_VERIFICATION_URL", env("EMAIL_VERIFICATION_URL", default=""))
REGISTRATION_COMPLETE_URL = _frontend_url(
    "REGISTRATION_COMPLETE_URL", env("REGISTRATION_COMPLETE_URL", default="")
)
