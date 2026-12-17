"""
Safety rules for running tests against PostgreSQL. Pure functions, no Django
imports, so settings, conftest and unit tests can all use them.

Layers (each independent):
  1. resolve_test_db_name(): the configured name must look like a test database
     and must not be the development database.      (settings load)
  2. configuration_problem(): a PostgreSQL run needs a validated name at all.
                                                      (pytest session start)
  3. check_live_target(): the database we are ACTUALLY connected to is the
     expected test database, on PostgreSQL 18, on the configured TCP port.
                                                      (before any scratch DDL or
                                                       destructive test)
"""

import re

# Lower-case, ends in "_test", at most 63 characters (PostgreSQL's limit).
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,57}_test$")

# The development server is PostgreSQL 18; this refuses the old PG 14 install.
REQUIRED_PG_VERSION_NUM = range(180000, 190000)


def resolve_test_db_name(value, dev_name):
    """
    Return the validated test database name, or None when ``value`` is empty.
    Raises ValueError for anything that is not clearly a separate test database.
    """
    value = (value or "").strip()
    if not value:
        return None
    if not NAME_PATTERN.fullmatch(value):
        raise ValueError(
            f"DB_TEST_NAME {value!r} must be lower-case letters, digits and underscores, "
            "start with a letter and end in '_test'."
        )
    if value.lower() == (dev_name or "").lower():
        raise ValueError("DB_TEST_NAME must differ from DB_NAME.")
    return value


def is_postgresql(db_settings):
    return db_settings.get("ENGINE", "").endswith("postgresql")


def configuration_problem(db_settings):
    """A message if a PostgreSQL run is not safely configured, else None."""
    if not is_postgresql(db_settings):
        return None
    name = (db_settings.get("TEST") or {}).get("NAME")
    if not name:
        return (
            "PostgreSQL test runs need DB_TEST_NAME (e.g. leo_crm_test) in .env, naming an "
            "existing empty database. Run with: pytest --reuse-db -m pg"
        )
    try:
        resolve_test_db_name(name, db_settings.get("NAME"))
    except ValueError as exc:
        return str(exc)
    return None


def check_live_target(cursor, *, expected_name, dev_name, expected_port):
    """
    Inspect the connection behind ``cursor`` and return a list of problems
    (empty means safe). Run this BEFORE any DDL or destructive statement.
    """
    cursor.execute(
        "SELECT current_database(), current_setting('server_version_num')::int, "
        "inet_server_port()"
    )
    dbname, version_num, port = cursor.fetchone()
    problems = []
    if dbname != expected_name:
        problems.append(f"connected to {dbname!r}, expected {expected_name!r}")
    if not dbname.endswith("_test"):
        problems.append(f"database name {dbname!r} does not end in '_test'")
    if dbname.lower() == (dev_name or "").lower():
        problems.append(f"database {dbname!r} is the development database")
    if version_num not in REQUIRED_PG_VERSION_NUM:
        problems.append(f"server_version_num {version_num} is not PostgreSQL 18")
    if port is None:
        problems.append("connection is not TCP (inet_server_port() is NULL)")
    elif int(port) != int(expected_port):
        problems.append(f"server port {port} is not the configured DB_PORT {expected_port}")
    return problems


class UnsafeTarget(RuntimeError):
    """A migration or test was about to act on something other than the test database."""


# The expected target, captured at pytest session start. It must be captured
# BEFORE Django swaps settings["NAME"] to the test name, or the development
# database name would be lost.
_TARGET = {}


def capture_target(db_settings):
    _TARGET.clear()
    _TARGET.update(
        expected_name=db_settings["TEST"]["NAME"],
        dev_name=db_settings["NAME"],
        expected_port=int(db_settings["PORT"]),
    )


def captured_target():
    return dict(_TARGET)
