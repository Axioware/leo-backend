import pytest
from django.core.cache import cache

from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.accounts.models import User
from apps.invitations.tests.conftest import ivt  # noqa: F401  (invitations fixtures, for the Stage 9 checks)


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def person(db):
    return User.objects.create_user(email="person@example.com", password="Sufficiently-long-9")


@pytest.fixture
def sent(django_capture_on_commit_callbacks):
    """``with sent():`` runs the after-commit email, as a real request would."""
    return lambda: django_capture_on_commit_callbacks(execute=True)
