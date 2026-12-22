import pytest

from apps.access.tests.pg.concurrency import Harness
from apps.common import retry


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    """A retry would hide a lock-ordering fault. The retry tests switch it back on."""
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    """Torn down before the database flush, so no worker can still hold a lock."""
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()
