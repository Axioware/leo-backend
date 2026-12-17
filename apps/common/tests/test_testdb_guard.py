"""Rules that keep PostgreSQL test runs away from the development database (no database needed)."""

import importlib
import sys

import pytest

from config.testdb import (
    NAME_PATTERN,
    check_live_target,
    configuration_problem,
    resolve_test_db_name,
)

DEV = "leo_crm_dev"
PG = "django.db.backends.postgresql"


# --- 1. name rules ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["leo_crm_test", "leo_crm_ci_test", "a_test", "x1_y2_test"])
def test_valid_names_are_accepted(name):
    assert resolve_test_db_name(name, DEV) == name


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_empty_means_not_configured(empty):
    assert resolve_test_db_name(empty, DEV) is None


@pytest.mark.parametrize(
    "bad",
    [
        "leo_crm_dev", "test", "_test", "leo_crm", "leo_crm_test_x", "LEO_crm_test",
        "leo-crm_test", "leo crm_test", 'leo"_test', "leo;drop_test", "1leo_test",
        "postgres", "template1", "a" * 60 + "_test",
    ],
)
def test_unsafe_names_are_rejected(bad):
    with pytest.raises(ValueError):
        resolve_test_db_name(bad, DEV)


def test_surrounding_whitespace_from_the_env_file_is_stripped_but_inner_is_not():
    assert resolve_test_db_name("  leo_crm_test\n", DEV) == "leo_crm_test"
    with pytest.raises(ValueError):
        resolve_test_db_name("leo_crm\n_test", DEV)


def test_a_name_equal_to_the_dev_database_is_rejected_even_if_it_ends_in_test():
    with pytest.raises(ValueError, match="differ"):
        resolve_test_db_name("leo_crm_test", "LEO_CRM_TEST")


def test_the_pattern_caps_the_name_at_postgresqls_63_characters():
    assert NAME_PATTERN.fullmatch("a" * 58 + "_test")  # 63 characters
    assert NAME_PATTERN.fullmatch("a" * 59 + "_test") is None  # 64


# --- settings wiring ---------------------------------------------------------------


@pytest.fixture
def load_test_settings(monkeypatch):
    """Import config.settings.test afresh under a given DB_TEST_NAME; restore afterwards."""
    saved = sys.modules.get("config.settings.test")

    def load(value):
        if value is None:
            monkeypatch.delenv("DB_TEST_NAME", raising=False)
        else:
            monkeypatch.setenv("DB_TEST_NAME", value)
        sys.modules.pop("config.settings.test", None)
        return importlib.import_module("config.settings.test")

    yield load
    sys.modules.pop("config.settings.test", None)
    if saved is not None:
        sys.modules["config.settings.test"] = saved


def test_settings_set_the_test_name_only_when_configured(load_test_settings):
    mod = load_test_settings("leo_crm_test")
    assert mod.DATABASES["default"]["TEST"] == {"NAME": "leo_crm_test"}
    assert mod.DATABASES["default"]["CONN_MAX_AGE"] == 0
    has_test_name = "TEST" in load_test_settings(None).DATABASES["default"]
    assert has_test_name is False


def test_settings_refuse_an_unsafe_name(load_test_settings):
    from django.core.exceptions import ImproperlyConfigured

    for bad in ("leo_crm_dev", "leo_crm"):
        with pytest.raises(ImproperlyConfigured):
            load_test_settings(bad)


# --- 2. session guard ---------------------------------------------------------------


def test_sqlite_runs_need_no_configuration():
    assert configuration_problem({"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}) is None


def test_a_postgresql_run_without_a_test_name_is_refused():
    assert "DB_TEST_NAME" in configuration_problem({"ENGINE": PG, "NAME": DEV})


def test_a_postgresql_run_with_a_valid_test_name_is_allowed():
    assert configuration_problem({"ENGINE": PG, "NAME": DEV, "TEST": {"NAME": "leo_crm_test"}}) is None


def test_a_dev_name_smuggled_into_test_settings_is_still_refused():
    assert configuration_problem({"ENGINE": PG, "NAME": DEV, "TEST": {"NAME": DEV}})


# --- 3. live target -------------------------------------------------------------------


class FakeCursor:
    def __init__(self, dbname="leo_crm_test", version=180006, port=5433):
        self.row = (dbname, version, port)

    def execute(self, sql, params=None):
        assert "current_database()" in sql and "inet_server_port()" in sql

    def fetchone(self):
        return self.row


def problems(**cursor_kwargs):
    return check_live_target(
        FakeCursor(**cursor_kwargs), expected_name="leo_crm_test", dev_name=DEV, expected_port=5433
    )


def test_the_expected_target_has_no_problems():
    assert problems() == []


@pytest.mark.parametrize(
    "kwargs,fragment",
    [
        ({"dbname": DEV}, "expected 'leo_crm_test'"),
        ({"dbname": "other_test"}, "expected 'leo_crm_test'"),
        ({"dbname": "leo_crm"}, "does not end in '_test'"),
        ({"version": 140012}, "not PostgreSQL 18"),
        ({"version": 170005}, "not PostgreSQL 18"),
        ({"version": 190001}, "not PostgreSQL 18"),
        ({"port": 5432}, "not the configured DB_PORT"),
        ({"port": None}, "not TCP"),
    ],
)
def test_every_mismatch_is_reported(kwargs, fragment):
    assert any(fragment in p for p in problems(**kwargs))


def test_connecting_to_the_dev_database_is_flagged_even_when_it_was_expected():
    found = check_live_target(
        FakeCursor(dbname=DEV), expected_name=DEV, dev_name=DEV, expected_port=5433
    )
    assert any("development database" in p for p in found)
