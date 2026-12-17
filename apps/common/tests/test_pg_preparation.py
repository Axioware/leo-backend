"""
Checks of the prepared PostgreSQL test database (Stage 7.1). Marked ``pg``:
skipped unless the default database is PostgreSQL; run with
``pytest --reuse-db -m pg``. They use a raw connection (the ``pg_connection``
fixture, verified before use) and never Django's ``db`` fixture, so no
migration is applied.
"""

from contextlib import contextmanager

import psycopg
import pytest

from config.testdb import captured_target, check_live_target

pytestmark = pytest.mark.pg


def expected():
    # Captured at session start: after Django's setup, settings NAME is the test name.
    return captured_target()


@contextmanager
def scratch_transaction(conn):
    """
    Everything inside is ALWAYS rolled back: on success, on an assertion failure
    and on any error. The target is verified again before any DDL is sent.
    """
    with conn.cursor() as cur:
        problems = check_live_target(cur, **expected())
    assert not problems, problems
    try:
        with conn.transaction(force_rollback=True):
            yield conn
    finally:
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            conn.rollback()  # belt and braces


def scratch_objects(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT (SELECT count(*) FROM pg_class WHERE relname LIKE '_s71_%'), "
            "(SELECT count(*) FROM pg_proc WHERE proname LIKE '_s71_%')"
        )
        return cur.fetchone()


# --- the prepared database ---------------------------------------------------------


def test_live_target_is_the_configured_test_database(pg_connection):
    with pg_connection.cursor() as cur:
        assert check_live_target(cur, **expected()) == []
        cur.execute("SELECT current_database()")
        name = cur.fetchone()[0]
    assert name == expected()["expected_name"]
    assert name.endswith("_test") and name != expected()["dev_name"]


def test_role_has_no_elevated_privileges(pg_connection):
    with pg_connection.cursor() as cur:
        cur.execute(
            "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname = current_user"
        )
        assert cur.fetchone() == (False, False, False, False, False)


def test_database_is_owned_by_the_app_role_and_matches_the_dev_database_settings(pg_connection):
    target = expected()
    with pg_connection.cursor() as cur:
        cur.execute(
            "SELECT pg_get_userbyid(datdba) = current_user, pg_encoding_to_char(encoding), "
            "datcollate, datctype FROM pg_database WHERE datname = %s",
            [target["expected_name"]],
        )
        owned, *test_settings = cur.fetchone()
        cur.execute(
            "SELECT pg_encoding_to_char(encoding), datcollate, datctype "
            "FROM pg_database WHERE datname = %s",
            [target["dev_name"]],
        )
        dev_settings = list(cur.fetchone())  # catalog metadata only; dev is not connected to
    assert owned is True
    assert test_settings == dev_settings
    assert test_settings[0] == "UTF8"


# --- scratch DDL is always rolled back ---------------------------------------------


def test_the_role_can_create_a_table_function_and_trigger_and_it_all_rolls_back(pg_connection):
    assert scratch_objects(pg_connection) == (0, 0)
    with scratch_transaction(pg_connection) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE _s71_scratch (id integer PRIMARY KEY, v text)")
            cur.execute(
                "CREATE FUNCTION _s71_scratch_fn() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'blocked by trigger'; END $$"
            )
            cur.execute(
                "CREATE TRIGGER _s71_scratch_trg BEFORE UPDATE OR DELETE ON _s71_scratch "
                "FOR EACH ROW EXECUTE FUNCTION _s71_scratch_fn()"
            )
            cur.execute("INSERT INTO _s71_scratch VALUES (1, 'a')")
            with pytest.raises(psycopg.errors.RaiseException, match="blocked by trigger"):
                with conn.transaction():  # savepoint: the failed UPDATE does not poison the rest
                    cur.execute("UPDATE _s71_scratch SET v = 'b' WHERE id = 1")
            cur.execute("SELECT v FROM _s71_scratch WHERE id = 1")
            assert cur.fetchone() == ("a",)
        relations, functions = scratch_objects(conn)  # visible inside the transaction
        assert relations >= 1 and functions == 1
    assert scratch_objects(pg_connection) == (0, 0)  # gone after


def test_scratch_ddl_is_rolled_back_even_when_the_body_fails(pg_connection):
    with pytest.raises(RuntimeError, match="boom"):
        with scratch_transaction(pg_connection) as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE _s71_scratch_fail (id integer)")
                cur.execute("CREATE FUNCTION _s71_fail_fn() RETURNS int LANGUAGE sql AS 'SELECT 1'")
            raise RuntimeError("boom")
    assert scratch_objects(pg_connection) == (0, 0)


def test_scratch_ddl_is_rolled_back_when_a_statement_fails(pg_connection):
    with pytest.raises(psycopg.errors.UndefinedTable):
        with scratch_transaction(pg_connection) as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE _s71_scratch_sqlfail (id integer)")
                cur.execute("SELECT * FROM _s71_table_that_does_not_exist")
    assert scratch_objects(pg_connection) == (0, 0)


class SpyCursor:
    def __init__(self, real, sent):
        self.real, self.sent = real, sent

    def __enter__(self):
        self.real.__enter__()
        return self

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)

    def execute(self, query, *args, **kwargs):
        self.sent.append(str(query))
        return self.real.execute(query, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.real, name)


class SpyConnection:
    """Records every statement; opening a transaction (where DDL would run) fails the test."""

    def __init__(self, real):
        self.real, self.sent, self.transactions = real, [], 0

    def cursor(self, *a, **k):
        return SpyCursor(self.real.cursor(*a, **k), self.sent)

    def transaction(self, *a, **k):
        self.transactions += 1
        return self.real.transaction(*a, **k)

    def __getattr__(self, name):
        return getattr(self.real, name)


def test_no_ddl_is_sent_when_the_target_check_fails(pg_connection, monkeypatch):
    """The pre-check runs first: a wrong target raises before any transaction or statement."""
    import apps.common.tests.test_pg_preparation as me

    real_expected = expected()
    monkeypatch.setattr(me, "expected", lambda: {**real_expected, "expected_name": "somewhere_else_test"})
    spy = SpyConnection(pg_connection)
    with pytest.raises(AssertionError):
        with me.scratch_transaction(spy):
            pytest.fail("body must not run")  # pragma: no cover
    assert spy.transactions == 0
    assert len(spy.sent) == 1 and spy.sent[0].lstrip().upper().startswith("SELECT CURRENT_DATABASE()")
    assert scratch_objects(pg_connection) == (0, 0)
