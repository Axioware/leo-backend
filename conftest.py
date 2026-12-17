"""
Project-wide pytest configuration: PostgreSQL safety.

SQLite runs (the normal workflow) are untouched. PostgreSQL runs are explicit:

    pytest --reuse-db -m pg          use the prepared, empty ${DB_TEST_NAME}

Never use --create-db: it drops the database first, and the app role has no
CREATEDB to create it again.

Guards, in order:
  1. settings validation (config/settings/test.py)
  2. session start: configuration check; capture the expected target; a
     tripwire refusing any connection except the test database (and the
     ``postgres`` maintenance database Django uses to look it up) on DB_PORT
  3. before Django's database setup (which migrates): the raw connection is
     verified and Django's test name must equal DB_TEST_NAME
  4. before EVERY migrate run (pre_migrate): the connection is verified
  5. before any test marked ``pg``: the connection is verified
"""

import collections

import psycopg
import pytest
from django.conf import settings
from django.db import connections
from django.db.models.signals import pre_migrate

from config.testdb import (
    UnsafeTarget,
    capture_target,
    captured_target,
    check_live_target,
    configuration_problem,
    is_postgresql,
)

# (database name, port) of every connection opened in a PostgreSQL session.
CONNECTIONS = collections.Counter()


def _db():
    return settings.DATABASES["default"]


def verify_cursor(cursor, where):
    problems = check_live_target(cursor, **captured_target())
    if problems:
        raise UnsafeTarget(f"Refusing ({where}): " + "; ".join(problems))


def verify_django_connection(where, using="default"):
    with connections[using].cursor() as cur:
        verify_cursor(cur, where)


def _verify_before_migrate(sender, using, **kwargs):
    verify_django_connection("before migrate", using)


def _install_tripwire():
    real_connect = psycopg.connect

    def guarded_connect(*args, **kwargs):
        target = captured_target()
        name, port = kwargs.get("dbname"), kwargs.get("port")
        if (
            args
            or name not in {target["expected_name"], "postgres"}
            or int(port or 0) != target["expected_port"]
        ):
            raise UnsafeTarget(f"Refusing to connect to database {name!r} on port {port!r}.")
        CONNECTIONS[(name, int(port))] += 1
        return real_connect(*args, **kwargs)

    psycopg.connect = guarded_connect


def pytest_sessionstart(session):
    problem = configuration_problem(_db())
    if problem:
        raise pytest.UsageError(problem)
    if is_postgresql(_db()):
        capture_target(_db())
        _install_tripwire()
        pre_migrate.connect(_verify_before_migrate, dispatch_uid="pg_test_target_guard")


def pytest_terminal_summary(terminalreporter):
    if CONNECTIONS:
        seen = ", ".join(f"{n}:{p} x{c}" for (n, p), c in sorted(CONNECTIONS.items()))
        terminalreporter.write_line(f"PostgreSQL connections opened: {seen}")


def pytest_collection_modifyitems(config, items):
    if is_postgresql(_db()):
        return
    skip = pytest.mark.skip(reason="needs PostgreSQL (DATABASES['default'] is not PostgreSQL)")
    for item in items:
        if item.get_closest_marker("pg"):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def pg_connection():
    """
    A raw autocommit connection to the configured test database, verified
    before it is handed out. Tests must not run DDL on any other raw connection.
    """
    db, target = _db(), captured_target()
    conn = psycopg.connect(
        dbname=target["expected_name"], user=db["USER"], password=db["PASSWORD"],
        host=db["HOST"], port=db["PORT"], autocommit=True, connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            verify_cursor(cur, "raw connection")
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="session")
def pg_setup_precheck(request):
    """Runs before Django's database setup, i.e. before the first migration."""
    if not is_postgresql(_db()):
        return
    request.getfixturevalue("pg_connection")
    planned = connections["default"].creation._get_test_db_name()  # no I/O
    if planned != captured_target()["expected_name"]:
        raise UnsafeTarget(f"Django would set up {planned!r}, not the configured test database.")


@pytest.fixture(scope="session")
def django_db_setup(pg_setup_precheck, django_db_setup, django_db_blocker):
    """
    Wraps pytest-django's setup: the precheck runs first (argument order), then
    the parent sets up (and migrates) the database, then it is verified again.
    """
    if is_postgresql(_db()):
        with django_db_blocker.unblock():
            verify_django_connection("after database setup")


@pytest.fixture(autouse=True)
def _pg_live_guard(request):
    """For tests marked ``pg``: verify the real target before the test body runs."""
    if not request.node.get_closest_marker("pg") or not is_postgresql(_db()):
        return
    request.getfixturevalue("pg_connection")  # verified once per session
    uses_django_db = request.node.get_closest_marker("django_db") or (
        {"db", "transactional_db"} & set(request.fixturenames)
    )
    if uses_django_db:
        # Django's own connection is what such a test uses: verify it too, after
        # pytest-django has pointed it at the test database.
        request.getfixturevalue("django_db_setup")
        blocker = request.getfixturevalue("django_db_blocker")
        with blocker.unblock():
            verify_django_connection("django connection")
