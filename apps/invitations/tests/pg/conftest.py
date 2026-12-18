import pytest

from apps.access.tests.pg.concurrency import Harness
from apps.common import retry


@pytest.fixture(autouse=True)
def _deadlock_retry_off(monkeypatch):
    """A retry would hide a lock-ordering fault."""
    monkeypatch.setattr(retry, "MAX_ATTEMPTS", 1)


@pytest.fixture
def harness(transactional_db, monkeypatch):
    h = Harness(monkeypatch)
    try:
        yield h
    finally:
        h.close()
