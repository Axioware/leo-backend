import pytest
from django.db import migrations

from apps.common import db


def test_composite_foreign_key_sql_and_reverse():
    op = db.composite_foreign_key(
        "accounts_membershipjobrole",
        "accounts_mjr_company_membership_fk",
        ("company_id", "membership_id"),
        "accounts_companymembership",
        ("company_id", "id"),
    )
    assert isinstance(op, migrations.RunSQL)
    assert op.sql == (
        'ALTER TABLE "accounts_membershipjobrole" '
        'ADD CONSTRAINT "accounts_mjr_company_membership_fk" '
        'FOREIGN KEY ("company_id", "membership_id") '
        'REFERENCES "accounts_companymembership" ("company_id", "id");'
    )
    assert op.reverse_sql == (
        'ALTER TABLE "accounts_membershipjobrole" '
        'DROP CONSTRAINT "accounts_mjr_company_membership_fk";'
    )
    assert op.reversible


def test_composite_foreign_key_matches_existing_0003_sql():
    """The helper must produce exactly what migration 0003 spelled out by hand."""
    import importlib

    m0003 = importlib.import_module(
        "apps.accounts.migrations.0003_companymembership_access_level_jobrole_and_more"
    )
    hand_written = [o.sql for o in m0003.Migration.operations if isinstance(o, migrations.RunSQL)]
    built = [
        db.composite_foreign_key(
            "accounts_membershipjobrole", "accounts_mjr_company_membership_fk",
            ("company_id", "membership_id"), "accounts_companymembership", ("company_id", "id"),
        ).sql,
        db.composite_foreign_key(
            "accounts_membershipjobrole", "accounts_mjr_company_jobrole_fk",
            ("company_id", "job_role_id"), "accounts_jobrole", ("company_id", "id"),
        ).sql,
    ]
    assert built == hand_written


@pytest.mark.parametrize(
    "bad",
    ['x"; DROP TABLE y; --', "Upper", "has space", "", "1starts_digit", "a" * 64, None, "semi;colon"],
)
def test_identifiers_are_validated(bad):
    with pytest.raises(ValueError):
        db.composite_foreign_key(bad, "c", ("a",), "t", ("b",))
    with pytest.raises(ValueError):
        db.composite_foreign_key("t", bad, ("a",), "t", ("b",))
    with pytest.raises(ValueError):
        db.composite_foreign_key("t", "c", (bad,), "t", ("b",))
    with pytest.raises(ValueError):
        db.append_only_trigger(bad)


def test_column_count_mismatch_and_empty_rejected():
    with pytest.raises(ValueError):
        db.composite_foreign_key("t", "c", ("a", "b"), "t", ("x",))
    with pytest.raises(ValueError):
        db.composite_foreign_key("t", "c", (), "t", ())


def test_append_only_trigger_sql_and_reverse():
    op = db.append_only_trigger("access_accesschangelog")
    assert op.reversible
    create_fn, create_trg = op.sql
    assert 'CREATE FUNCTION "access_accesschangelog_append_only"()' in create_fn
    assert "%" not in create_fn  # no placeholder characters in the SQL text
    assert "BEFORE UPDATE OR DELETE" in create_trg
    assert 'ON "access_accesschangelog" FOR EACH ROW' in create_trg
    drop_trg, drop_fn = op.reverse_sql
    assert drop_trg.startswith('DROP TRIGGER "access_accesschangelog_append_only_trg"')
    assert drop_fn == 'DROP FUNCTION "access_accesschangelog_append_only"();'


def test_company_id_unique_constraint():
    c = db.company_id_unique_constraint("x_company_id_unique")
    assert c.fields == ("company", "id") and c.name == "x_company_id_unique"
