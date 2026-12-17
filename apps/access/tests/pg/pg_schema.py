"""
PostgreSQL helpers for the Stage 7.2 tests. Everything reads or migrates the
Django default connection, which pytest-django points at the test database and
which is verified before every migrate.
"""

from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from config.testdb import UnsafeTarget, captured_target, check_live_target


def verify_target(where):
    with connection.cursor() as cur:
        problems = check_live_target(cur, **captured_target())
    if problems:
        raise UnsafeTarget(f"Refusing ({where}): " + "; ".join(problems))


def guarded_migrate(*args):
    """The only way these tests migrate. Verified here and again by pre_migrate."""
    verify_target(f"migrate {' '.join(args)}")
    out = StringIO()
    call_command("migrate", *args, interactive=False, stdout=out, verbosity=1)
    return out.getvalue()


def planned(*targets):
    """[("app.name", backwards)] that migrating to ``targets`` would run."""
    executor = MigrationExecutor(connection)
    return [(f"{m.app_label}.{m.name}", back) for m, back in executor.migration_plan(list(targets))]


def pending_forward():
    executor = MigrationExecutor(connection)
    return executor.migration_plan(executor.loader.graph.leaf_nodes())


def rows(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def table_names():
    return sorted(r[0] for r in rows("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))


def fingerprint(exclude_tables=()):
    """Normalized, order-independent description of the public schema."""
    skip = set(exclude_tables)
    columns = rows(
        """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               a.attidentity, pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
        """
    )
    constraints = rows(
        """
        SELECT c.relname, k.conname, k.contype::text, pg_get_constraintdef(k.oid), k.convalidated
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
        """
    )
    indexes = rows("SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'")
    triggers = rows(
        """
        SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT t.tgisinternal
        """
    )
    functions = rows(
        "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'"
    )
    keep = lambda items: sorted((tuple(i) for i in items if i[0] not in skip), key=repr)
    return {
        "columns": keep(columns),
        "constraints": keep(constraints),
        "indexes": keep(indexes),
        "triggers": keep(triggers),
        "functions": sorted((tuple(f) for f in functions), key=repr),
    }


def data_snapshot(tables, *, without_columns=None, where=None):
    """{table: (row count, md5 of its ordered rows)}."""
    without_columns, where = without_columns or {}, where or {}
    qn = connection.ops.quote_name
    out = {}
    for table in tables:
        cols = [
            r[0] for r in rows(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s ORDER BY column_name", [table]
            )
            if r[0] not in without_columns.get(table, ())
        ]
        row = f"ROW({', '.join('t.' + qn(c) for c in cols)})::text"
        condition = f"WHERE {where[table]}" if table in where else ""
        sql = (
            f"SELECT count(*), md5(coalesce(string_agg({row}, E'\\n' ORDER BY {row}), '')) "
            f"FROM {qn(table)} t {condition}"
        )
        out[table] = rows(sql)[0]
    return out
