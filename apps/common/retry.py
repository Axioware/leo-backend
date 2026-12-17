"""
Retrying a whole service transaction after a PostgreSQL deadlock.

A deadlock (SQLSTATE 40P01) means PostgreSQL rolled this transaction back to
break a cycle, so nothing of it was committed and running the operation again
from the start is safe. NOTHING else is retried: any other failure either will
happen again (validation, constraints), was asked for (lock and statement
timeouts), or leaves it unknown whether the commit happened (lost connection).

``retry_on_deadlock`` must decorate a function that opens its own transaction
and does ALL of its reads, locks, checks and writes inside it, and whose
arguments can be used again (no one-shot iterators).

When the caller already has a transaction open there is no retry: only its owner
can run it again, and the locks it took earlier would still be held.
"""

import logging
import random
import time
from functools import wraps

from django.db import OperationalError, transaction

logger = logging.getLogger("apps.common.retry")

DEADLOCK_DETECTED = "40P01"
MAX_ATTEMPTS = 3
DELAYS = (0.05, 0.2)  # seconds before the second and third attempt
JITTER = 0.5  # up to this fraction of the delay is added at random


def is_deadlock(exc):
    return getattr(exc.__cause__, "sqlstate", None) == DEADLOCK_DETECTED


def _caller_owns_transaction():
    connection = transaction.get_connection()
    return connection.in_atomic_block or not connection.get_autocommit()


def retry_on_deadlock(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if _caller_owns_transaction():
            return func(*args, **kwargs)
        for attempt in range(1, MAX_ATTEMPTS):
            try:
                return func(*args, **kwargs)
            except OperationalError as exc:
                # ``func``'s atomic block has exited here, also when the
                # deadlock was raised by COMMIT: rolled back, no lock held.
                if not is_deadlock(exc):
                    raise
            delay = DELAYS[min(attempt, len(DELAYS)) - 1]
            logger.warning(
                "deadlock in %s, attempt %s of %s; retrying",
                func.__qualname__, attempt, MAX_ATTEMPTS,
            )
            time.sleep(delay * (1 + random.uniform(0, JITTER)))
        return func(*args, **kwargs)  # the last attempt: errors go to the caller

    return wrapper
