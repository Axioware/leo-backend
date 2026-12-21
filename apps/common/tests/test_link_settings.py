"""
Production must not email tokens inside links to localhost: the four frontend link pages are
required there, as https URLs on a real host. Development and test keep their localhost defaults.
Each case loads the settings module in a fresh interpreter with a controlled environment.
"""

import os
import subprocess
import sys

import pytest

from .test_cache_settings import ROOT, VALID_LINKS

LINKS = tuple(VALID_LINKS)
PROGRAM = (
    "import sys; sys.path.insert(0, %r); import importlib; "
    "m = importlib.import_module(%r); print('|'.join(getattr(m, n) for n in %r))"
)


def load(module, **env):
    base = {k: v for k, v in os.environ.items() if k not in LINKS and k != "REDIS_URL"}
    base.update(SECRET_KEY="x" * 50, ALLOWED_HOSTS="example.com", EMAIL_HOST="smtp.example.com",
                REDIS_URL="redis://127.0.0.1:6379/1")
    base.update(env)
    base = {k: v for k, v in base.items() if v is not None}  # None = leave the variable out
    return subprocess.run(
        [sys.executable, "-c", PROGRAM % (str(ROOT), module, LINKS)],
        capture_output=True, text=True, env=base, cwd=ROOT,
    )


def prod(name, value):
    return load("config.settings.prod", **{**VALID_LINKS, name: value})


def test_production_starts_with_four_https_links():
    result = load("config.settings.prod", **VALID_LINKS)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().split("|") == [VALID_LINKS[n] for n in LINKS]


@pytest.mark.parametrize("name", LINKS)
def test_each_link_is_required_in_production(name):
    result = prod(name, None)
    assert result.returncode != 0 and "ImproperlyConfigured" in result.stderr
    assert f"{name} is missing or empty" in result.stderr


@pytest.mark.parametrize("name", LINKS)
@pytest.mark.parametrize("value,reason", [
    ("", "is missing or empty"),
    ("   ", "is missing or empty"),
    ("http://app.example.com/page", "must use https"),
    ("ftp://app.example.com/page", "must use https"),
    ("app.example.com/page", "must use https"),
    ("not a url", "must use https"),
    ("https://", "is not a valid URL"),
    ("https:///path-only", "is not a valid URL"),
    ("https://app.example.com:99999/page", "is not a valid URL"),
    ("https://app.exa mple.com/page", "is not a valid URL"),
    ("https://[::1/page", "is not a valid URL"),
    ("https://localhost/page", "localhost or a loopback"),
    ("https://LOCALHOST:3000/page", "localhost or a loopback"),
    ("https://app.localhost/page", "localhost or a loopback"),
    ("https://127.0.0.1/page", "localhost or a loopback"),
    ("https://127.8.9.10:443/page", "localhost or a loopback"),
    ("https://[::1]/page", "localhost or a loopback"),
    ("https://0.0.0.0/page", "localhost or a loopback"),
    ("https://169.254.1.1/page", "localhost or a loopback"),
    ("https://user:pw@app.example.com/page", "must not contain credentials"),
    ("https://app.example.com/page#frag", "must not contain a fragment"),
])
def test_production_refuses_a_bad_link(name, value, reason):
    result = prod(name, value)
    assert result.returncode != 0 and "ImproperlyConfigured" in result.stderr
    assert name in result.stderr and reason in result.stderr


def test_a_refused_link_is_not_echoed_back():
    result = prod("PASSWORD_RESET_URL", "http://user:Secret-Pw-777@internal.example.com/reset?k=Key-999")
    assert result.returncode != 0
    for secret in ("Secret-Pw-777", "Key-999", "internal.example.com"):
        assert secret not in result.stderr


@pytest.mark.parametrize("value", [
    "https://app.example.com/invite/accept",
    "https://app.example.com:8443/invite/accept?source=email",
    "https://203.0.113.10/invite",
    " https://app.example.com/invite ",
])
def test_production_accepts_valid_https_links(value):
    result = prod("INVITATION_ACCEPT_URL", value)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().split("|")[0] == value.strip()


LOCAL_LINKS = {
    "INVITATION_ACCEPT_URL": "http://localhost:3000/invite/accept",
    "PASSWORD_RESET_URL": "http://localhost:3000/reset-password",
    "EMAIL_VERIFICATION_URL": "http://localhost:3000/verify-email",
    "REGISTRATION_COMPLETE_URL": "http://127.0.0.1:3000/register/complete",
}


@pytest.mark.parametrize("module", ["config.settings.base", "config.settings.dev", "config.settings.test"])
def test_development_and_test_still_accept_local_http_links(module):
    """Unchanged outside production: localhost http links (the development defaults) are fine."""
    result = load(module, REDIS_URL=None, **LOCAL_LINKS)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().split("|") == [LOCAL_LINKS[n] for n in LINKS]


def test_the_development_defaults_are_unchanged():
    from django.conf import settings

    for name, path in (("INVITATION_ACCEPT_URL", "/invite/accept"), ("PASSWORD_RESET_URL", "/reset-password"),
                       ("EMAIL_VERIFICATION_URL", "/verify-email"), ("REGISTRATION_COMPLETE_URL", "/register/complete")):
        assert getattr(settings, name).endswith(path)
