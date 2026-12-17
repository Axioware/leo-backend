"""
Helpers for migrations that need PostgreSQL features Django cannot declare.

They only BUILD operations/SQL; they never touch a database. Identifiers are
validated against a strict pattern because they are interpolated into SQL.
Every operation returned here is reversible.
"""

import re

from django.db import migrations, models

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")
_MAX_IDENTIFIER = 63  # PostgreSQL's limit


def _ident(name):
    if not isinstance(name, str) or not _IDENTIFIER.match(name) or len(name) > _MAX_IDENTIFIER:
        raise ValueError(f"Unsafe or invalid SQL identifier: {name!r}")
    return f'"{name}"'


def _columns(names):
    if not names:
        raise ValueError("At least one column is required")
    return ", ".join(_ident(n) for n in names)


def company_id_unique_constraint(name):
    """
    UNIQUE (company, id): the target that composite foreign keys point to.
    Use in ``Meta.constraints`` of any tenant-owned model that is referenced by
    another tenant-owned model.
    """
    return models.UniqueConstraint(fields=["company", "id"], name=name)


def composite_foreign_key(table, constraint, columns, ref_table, ref_columns):
    """
    ``ALTER TABLE table ADD CONSTRAINT constraint FOREIGN KEY (columns)
    REFERENCES ref_table (ref_columns)``, with the matching DROP as reverse.

    Typically ``columns=("company_id", "membership_id")`` referencing
    ``("company_id", "id")``: PostgreSQL then rejects any row whose two sides
    belong to different companies. The referenced columns must already carry a
    UNIQUE constraint (see ``company_id_unique_constraint``). Not deferrable, so
    a violation fails at the statement. Nullable columns follow MATCH SIMPLE:
    the check is skipped when any column is NULL.
    """
    if len(columns) != len(ref_columns):
        raise ValueError("columns and ref_columns must have the same length")
    return migrations.RunSQL(
        sql=(
            f"ALTER TABLE {_ident(table)} ADD CONSTRAINT {_ident(constraint)} "
            f"FOREIGN KEY ({_columns(columns)}) "
            f"REFERENCES {_ident(ref_table)} ({_columns(ref_columns)});"
        ),
        reverse_sql=(
            f"ALTER TABLE {_ident(table)} DROP CONSTRAINT {_ident(constraint)};"
        ),
    )


def append_only_trigger(table):
    """
    Make ``table`` append-only: any row UPDATE or DELETE raises an error.

    Limits: TRUNCATE is not blocked by a row trigger (it is not a row change;
    only table owners and superusers can run it, and test flushes rely on it),
    and a superuser or the table owner can drop the trigger. It guards against
    application code and ordinary SQL, not against a database administrator.
    """
    function = f"{table}_append_only"
    trigger = f"{table}_append_only_trg"
    return migrations.RunSQL(
        sql=[
            (
                f"CREATE FUNCTION {_ident(function)}() RETURNS trigger "
                f"LANGUAGE plpgsql AS $fn$ BEGIN "
                f"RAISE EXCEPTION USING MESSAGE = TG_TABLE_NAME || ' is append-only', "
                f"ERRCODE = 'integrity_constraint_violation'; "
                f"END; $fn$;"
            ),
            (
                f"CREATE TRIGGER {_ident(trigger)} BEFORE UPDATE OR DELETE "
                f"ON {_ident(table)} FOR EACH ROW EXECUTE FUNCTION {_ident(function)}();"
            ),
        ],
        reverse_sql=[
            f"DROP TRIGGER {_ident(trigger)} ON {_ident(table)};",
            f"DROP FUNCTION {_ident(function)}();",
        ],
    )
