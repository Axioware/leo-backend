import pytest

from apps.common import retry

from .concurrency import Harness


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    """
    A retry would hide a lock-ordering fault, so these tests run one attempt.
    test_pg_retry.py switches it back on.
    """
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    """Torn down before the database flush, so no worker can still hold a lock."""
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()
