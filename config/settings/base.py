"""
Base settings shared by every environment.

Environment-specific modules (dev, prod, test) import everything from here and
override what they need. Values come from environment variables (optionally
loaded from a .env file in the project root) via django-environ.
"""

from datetime import timedelta
from pathlib import Path

import environ

# <project root>/config/settings/base.py -> parents[2] is the project root
BASE_DIR = Path(__file__).resolve().parents[2]

env = environ.Env()
# Real environment variables always win over values in the .env file.
env.read_env(BASE_DIR / ".env", overwrite=False)

# --- Core -------------------------------------------------------------------
# SECRET_KEY has no default on purpose: a missing key must fail loudly.
SECRET_KEY = env("SECRET_KEY")
DEBUG = False
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt",
    "django_filters",
    "drf_spectacular",
    "corsheaders",
    "rest_framework_simplejwt.token_blacklist",
]

LOCAL_APPS = [
    "apps.accounts",
    "apps.common",
    "apps.access",
    "apps.teams",
    "apps.invitations",
    "apps.authn",
    "apps.members",
    "apps.availability",
    "apps.pipelines",
    "apps.sources",
    "apps.contacts",
    "apps.leads",
    "apps.deal_settings",
    "apps.deals",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",  # must be before CommonMiddleware
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --- Database (PostgreSQL via psycopg 3) --------------------------------------
# Separate variables instead of DATABASE_URL so passwords with special
# characters need no URL-escaping. The password is only ever read from the
# environment / .env, never hardcoded.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME"),
        "USER": env("DB_USER"),
        "PASSWORD": env("DB_PASSWORD"),
        "HOST": env("DB_HOST", default="127.0.0.1"),
        "PORT": env("DB_PORT", default="5433"),
        "CONN_MAX_AGE": env.int("DB_CONN_MAX_AGE", default=60),
        # Multi-step business operations use explicit transactions in the
        # service layer instead of wrapping every request.
        "ATOMIC_REQUESTS": False,
    }
}

# --- Authentication -------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
]

# Applied whenever a NEW password is chosen: registration, invitation acceptance, reset, change,
# the Django admin forms and the createsuperuser/changepassword commands (validate_password).
# Never at login: existing shorter passwords keep working, and nobody is forced to reset.
# 10 characters matches the frontend (Stage 10, step 5); it is a step up from Django's 8, not the
# 15 that NIST SP 800-63B-4 asks for when a password is the only factor.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- Internationalisation ---------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"  # per-company time zones are handled in application code
USE_I18N = True
USE_TZ = True

# --- Static files -------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# --- Email (Django 6.1 MAILERS setting; console by default) -----------------------
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.console.EmailBackend",
    },
}

# --- Django REST Framework ------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # JWT plus the credentials-version check (apps.authn): a password change ends every session.
        "apps.authn.authentication.SessionJWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    # JSON only here; development adds the browsable API.
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Public token endpoints (invitation preview/accept) are throttled per client.
    # How many reverse proxies sit in front of the app. 0 = trust only the socket address, so a
    # client cannot dodge a throttle by sending X-Forwarded-For. Behind a proxy set NUM_PROXIES.
    "NUM_PROXIES": env.int("NUM_PROXIES", default=0),
    "DEFAULT_THROTTLE_RATES": {
        "invitation_token": "30/min",
        "invitation_send_link": "5/hour",  # public send-link (emails the invited address), per client
        "auth_public": "10/min",  # login, verify-email, token refresh (per client address)
        "auth_login": "10/min",  # login, per client address
        "auth_refresh": "30/min",  # refresh and logout, per client address
        "auth_register": "10/hour",  # self-registration (when enabled), per client address
        "auth_email": "5/hour",  # anything that sends an email (resend, password reset)
        "auth_password_change": "10/hour",  # password change, per signed-in account
        "auth_profile": "30/hour",  # profile edits (PATCH /auth/me/), per signed-in account
        "workspace_create": "5/hour",  # POST /auth/me/workspaces/, per signed-in account
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=15),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    # A refresh token works once: using it issues a new one and blacklists the old.
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "LEO CRM API",
    "DESCRIPTION": "Backend API for the LEO CRM clone.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Stage 11.4: two choice sets share the field name "effect". Name both, so the permission
    # overrides' enum keeps the name it had (EffectEnum) and time off's gets its own.
    "ENUM_NAME_OVERRIDES": {
        "EffectEnum": ["grant", "deny"],
        "TimeOffEffectEnum": "apps.availability.constants.TIME_OFF_EFFECTS",
        # L1b-4a.1: a person's kind and a deal contact's role are now also request fields, so they
        # appear in several components next to other "kind" / "role" choice sets. Name them.
        "ContactKindEnum": "apps.contacts.models.ContactKind",
        "ContactRoleEnum": "apps.leads.constants.CONTACT_ROLES",
        # D2.0: the board kind now appears in two components (Board, BoardRef); keep its existing name.
        "BoardKindEnum": "apps.pipelines.models.Board.Kind",
        # D2.2c-3 H5: the hand-off default names, in the removal preview and the removal result.
        "HandoffDefaultEnum": ["dispo", "tc"],
        # D2.2c-1: a move-form field's required and otherwise_required share one choice set.
        "MoveFormRequirednessEnum": "apps.leads.move_form_serializers.REQUIREDNESS",
        # D1a-2b: a stage's move restriction (the bare field name "code" would give "CodeEnum").
        "MoveRestrictionCodeEnum": "apps.leads.gates.RESTRICTION_CODES",
        # D2.2c-3 H1: LeadDetail.current_deal.status is a second "status" choice set, so name both
        # (the company status keeps its existing name StatusEnum).
        # Both serializers publish bare values (Company.Status.values, Deal.Status.values).
        "StatusEnum": ["trial", "active", "suspended"],
        "DealStatusEnum": ["open", "cancelled", "closed"],
    },
}

# --- CORS / CSRF ---------------------------------------------------------------------
# Empty by default: nothing is allowed until explicitly configured.
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

# --- Invitations (Stage 9) ---------------------------------------------------------
INVITATION_LIFETIME_HOURS = 48  # LEO: a one-time link valid 48 hours
# Public send-link: at most this many fresh emailed links per invitation per hour (our choice).
INVITATION_LINK_EMAILS_PER_HOUR = 3
# The frontend page that receives the link; it posts the token back to
# /api/v1/invitations/accept/. No default that could point at a real site.
INVITATION_ACCEPT_URL = env("INVITATION_ACCEPT_URL", default="http://localhost:3000/invite/accept")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="LEO CRM <no-reply@localhost>")

# --- Cache (throttling counters must be shared by every worker) -------------------------
# REDIS_URL set -> Redis. Unset -> per-process local memory: fine for development and
# tests, NOT for production (config.settings.prod requires REDIS_URL).
REDIS_URL = env("REDIS_URL", default="")
if REDIS_URL:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# --- Email tokens (apps.authn) ---------------------------------------------------------
EMAIL_VERIFICATION_LIFETIME_HOURS = 24
PASSWORD_RESET_LIFETIME_MINUTES = 30
# The page of the frontend that posts the emailed reset token back to /api/v1/auth/password/reset/.
PASSWORD_RESET_URL = env("PASSWORD_RESET_URL", default="http://localhost:3000/reset-password")
# At most this many reset emails per address per hour (shared cache), on top of the per-client throttle.
PASSWORD_RESET_EMAILS_PER_ADDRESS_PER_HOUR = 3
# Wrong current passwords on /password/change/, per account, before too_many_attempts.
PASSWORD_CHANGE_FAILURES_PER_USER = 5
PASSWORD_CHANGE_FAILURE_WINDOW_SECONDS = 15 * 60
# The page of the frontend that posts the emailed token back to /api/v1/auth/verify-email/.
EMAIL_VERIFICATION_URL = env("EMAIL_VERIFICATION_URL", default="http://localhost:3000/verify-email")
# At most this many verification emails per address per hour (shared cache), on top of the
# per-client throttle: a stranger cannot flood someone's inbox from many addresses.
VERIFICATION_EMAILS_PER_ADDRESS_PER_HOUR = 3
# Registration is email-first: POST /api/v1/auth/register/ mails a one-time link; POST .../register/complete/
# (token + password + workspace) creates the verified account. Link lifetime and the frontend page:
REGISTRATION_LIFETIME_HOURS = 24

# --- Sessions (apps.authn) -------------------------------------------------------------
# Refresh rotation resets the 7-day window; this caps the whole chain (claim "sst" = session start).
AUTH_SESSION_MAX_DAYS = 30
# Failed logins are counted in the shared cache by a digest of the normalized address.
LOGIN_FAILURES_PER_CLIENT_AND_EMAIL = 5
LOGIN_FAILURES_PER_EMAIL = 20
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
REGISTRATION_COMPLETE_URL = env("REGISTRATION_COMPLETE_URL", default="http://localhost:3000/register/complete")
# Public sign-up (the two endpoints above). OFF unless explicitly enabled: LEO's observed
# onboarding is invitation-based, so self-registration is our own addition (not confirmed LEO behavior).
SELF_REGISTRATION_ENABLED = env.bool("SELF_REGISTRATION_ENABLED", default=False)

# Self-service creation of ANOTHER workspace by a signed-in account (Stage 10, step 6): off unless
# set, like self-registration (LEO's observed workspaces are set up by the vendor). When off,
# POST /api/v1/auth/me/workspaces/ answers 404. The limit counts workspaces an account ever
# created this way (Company.created_by); registration and operator workspaces do not count.
WORKSPACE_CREATION_ENABLED = env.bool("WORKSPACE_CREATION_ENABLED", default=False)
WORKSPACE_CREATION_LIMIT = 3
