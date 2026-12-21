"""Test settings."""

from .base import *  # noqa: F401,F403

DEBUG = False
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]

# Fast hasher: test suites create many users.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Real PostgreSQL runs use a pre-created, empty database (the app role has no
# CREATEDB): name it in DB_TEST_NAME and run `pytest --reuse-db -m pg`.
# Unset -> no explicit name, and the pytest session guard refuses PG runs.
from django.core.exceptions import ImproperlyConfigured  # noqa: E402

from config.testdb import resolve_test_db_name  # noqa: E402

try:
    _test_db_name = resolve_test_db_name(
        env("DB_TEST_NAME", default=""), DATABASES["default"]["NAME"]
    )
except ValueError as exc:
    raise ImproperlyConfigured(str(exc)) from None

# Copy, never mutate the dict shared with base.py. CONN_MAX_AGE=0: no idle
# connection may outlive a test and hold locks (concurrency tests).
_default_db = {**DATABASES["default"], "CONN_MAX_AGE": 0}
if _test_db_name:
    _default_db["TEST"] = {"NAME": _test_db_name}
DATABASES = {**DATABASES, "default": _default_db}

# Mail goes to django.core.mail.outbox, never over the network.
MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}

# Isolated tests never share a cache, whatever REDIS_URL says in the environment.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
