"""The cache holds the throttling counters: production must never fall back to per-process memory."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROGRAM = (
    "import sys; sys.path.insert(0, %r); import django.conf as c, importlib; "
    "m = importlib.import_module(%r); print(m.CACHES['default']['BACKEND'])"
)


VALID_LINKS = {
    "INVITATION_ACCEPT_URL": "https://app.example.com/invite/accept",
    "PASSWORD_RESET_URL": "https://app.example.com/reset-password",
    "EMAIL_VERIFICATION_URL": "https://app.example.com/verify-email",
    "REGISTRATION_COMPLETE_URL": "https://app.example.com/register/complete",
}


def load(module, **env):
    base = {k: v for k, v in os.environ.items() if k != "REDIS_URL"}
    base.update(SECRET_KEY="x" * 50, ALLOWED_HOSTS="example.com", EMAIL_HOST="smtp.example.com")
    base.update(VALID_LINKS)  # required in production since Stage 10 (see test_link_settings.py)
    base.update(env)
    return subprocess.run(
        [sys.executable, "-c", PROGRAM % (str(ROOT), module)],
        capture_output=True, text=True, env=base, cwd=ROOT,
    )


def test_production_refuses_to_start_without_redis():
    result = load("config.settings.prod")
    assert result.returncode != 0 and "REDIS_URL" in result.stderr


import pytest  # noqa: E402


@pytest.mark.parametrize("value", ["", "   ", "localhost:6379", "http://127.0.0.1:6379/1",
                                   "redis://", "redis:///1", "rediss://", "unix://", "unix:///",
                                   "memcached://127.0.0.1", "not a url"])
def test_production_refuses_an_empty_or_invalid_redis_url(value):
    result = load("config.settings.prod", REDIS_URL=value)
    assert result.returncode != 0 and "ImproperlyConfigured" in result.stderr
    assert "REDIS_URL must be a redis://" in result.stderr


def test_a_rejected_redis_url_is_not_echoed_back():
    result = load("config.settings.prod", REDIS_URL="http://user:pw-12345@cache.example.com/1")
    assert result.returncode != 0 and "pw-12345" not in result.stderr


@pytest.mark.parametrize("value", ["redis://127.0.0.1:6379/1", "rediss://cache.example.com:6380/0",
                                   "redis://:secret@cache.example.com/2", "unix:///var/run/redis/redis.sock"])
def test_production_accepts_supported_redis_urls(value):
    result = load("config.settings.prod", REDIS_URL=value)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "django.core.cache.backends.redis.RedisCache"


def test_production_uses_redis_when_configured():
    result = load("config.settings.prod", REDIS_URL="redis://127.0.0.1:6379/1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "django.core.cache.backends.redis.RedisCache"


def test_development_defaults_to_local_memory_and_uses_redis_when_set():
    assert load("config.settings.base").stdout.strip() == "django.core.cache.backends.locmem.LocMemCache"
    redis = load("config.settings.base", REDIS_URL="redis://127.0.0.1:6379/1")
    assert redis.stdout.strip() == "django.core.cache.backends.redis.RedisCache"


def test_the_test_settings_never_share_a_cache():
    result = load("config.settings.test", REDIS_URL="redis://127.0.0.1:6379/1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "django.core.cache.backends.locmem.LocMemCache"
