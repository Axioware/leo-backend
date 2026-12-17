"""
Stage 7.2: the append-only trigger on access_accesschangelog. Raw SQL, so the
ORM's own guards are not what refuses. Everything rolls back.

KNOWN LIMITATIONS (documented, not fixed here):
  * it is a ROW trigger on UPDATE/DELETE, so TRUNCATE is NOT blocked;
  * the table owner (the application role) can disable or drop it, or drop the
    table. It protects against ordinary writes, not privileged schema changes.
"""

import uuid

import pytest
from django.db import IntegrityError, connection, transaction

from apps.access.actors import Actor
from apps.access.services import change_access_level

from .pg_schema import rows

pytestmark = [pytest.mark.pg, pytest.mark.django_db]

TABLE = "access_accesschangelog"


@pytest.fixture
def entry(world):
    result = change_access_level(Actor.system(), world["user"], "read_only")
    return result.log_entries[0]


def execute(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params)


def snapshot(pk):
    return rows(f"SELECT t.*::text FROM {TABLE} t WHERE id = %s", [pk])


def test_trigger_structure():
    found = rows(
        "SELECT t.tgtype::int, t.tgenabled::text, p.proname, l.lanname, p.prosrc "
        "FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid JOIN pg_language l ON l.oid = p.prolang "
        "WHERE t.tgname = 'access_accesschangelog_append_only_trg'"
    )
    assert len(found) == 1
    tgtype, enabled, function, language, source = found[0]
    ROW, BEFORE, INSERT, DELETE, UPDATE, TRUNCATE = 1, 2, 4, 8, 16, 32
    assert tgtype == ROW | BEFORE | DELETE | UPDATE
    assert not tgtype & (INSERT | TRUNCATE)
    assert enabled == "O"
    assert (function, language) == ("access_accesschangelog_append_only", "plpgsql")
    assert "integrity_constraint_violation" in source and "append-only" in source


@pytest.mark.parametrize(
    "sql",
    [
        f"UPDATE {TABLE} SET new_value = 'tampered' WHERE id = %s",
        f"UPDATE {TABLE} SET new_value = new_value WHERE id = %s",  # even a no-op
        f"DELETE FROM {TABLE} WHERE id = %s",
    ],
)
def test_update_and_delete_are_rejected_and_the_row_is_unchanged(entry, sql):
    before = snapshot(entry.pk)
    with pytest.raises(IntegrityError, match="access_accesschangelog is append-only") as err:
        with transaction.atomic():
            execute(sql, [entry.pk])
    assert err.value.__cause__.sqlstate == "23000"
    assert snapshot(entry.pk) == before and len(before) == 1


def test_insert_is_accepted(entry):
    new_id = uuid.uuid4()
    execute(
        f"INSERT INTO {TABLE} (id, company_id, target_id, actor_id, operator_id, permission_id, "
        "source, kind, old_value, new_value, created_at) "
        f"SELECT %s, company_id, target_id, actor_id, operator_id, permission_id, "
        f"source, kind, old_value, new_value, now() FROM {TABLE} WHERE id = %s",
        [new_id, entry.pk],
    )
    assert len(snapshot(new_id)) == 1


def test_known_limitation_truncate_is_not_blocked(entry):
    """Records current behaviour. The statement is rolled back."""
    with transaction.atomic():
        execute("SET CONSTRAINTS ALL IMMEDIATE")  # no pending FK events, or TRUNCATE refuses
        execute(f"TRUNCATE {TABLE}")
        assert rows(f"SELECT count(*) FROM {TABLE}") == [(0,)]
        transaction.set_rollback(True)
    assert len(snapshot(entry.pk)) == 1
