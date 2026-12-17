"""Lock-related settings for PostgreSQL transactions. Changes no data."""

from contextlib import contextmanager

from django.db import connection


@contextmanager
def _local_setting(name, value):
    """
    Apply a transaction-local setting to the enclosed statements. Call inside
    atomic(). Does nothing on other databases.

    On success the previous value is put back, so later statements in the same
    transaction do not inherit it. On error nothing can be executed in the
    aborted transaction: the rollback that must follow (of the enclosing
    atomic(), savepoint or not) reverts the setting.
    """
    if connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting(%s)", [name])
        previous = cursor.fetchone()[0]
        cursor.execute("SELECT set_config(%s, %s, true)", [name, value])
    yield
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config(%s, %s, true)", [name, previous])


def local_lock_timeout(value):
    """Limits EACH wait for a lock."""
    return _local_setting("lock_timeout", value)


def local_statement_timeout(value):
    """Limits each enclosed statement as a whole, lock waits included."""
    return _local_setting("statement_timeout", value)
