"""
Stage D2.2c-2 Phase 1: the company's deal types. Additive: one new table with its constraints and
index, and a PostgreSQL trigger (``deal_settings_dealtype_guard``) that refuses to delete a deal
type (built-ins are only disabled, custom types are soft-removed with ``removed_at``; existing deals
keep their type) and refuses an UPDATE that changes its identity (``company_id``, ``key``,
``is_builtin``), whether or not any deal references it. No existing
table or row is touched, and no type is seeded here (new companies are seeded by
``provision_workspace`` / the Django admin; existing ones by ``seed_default_deal_types``).

Depends on deal_settings.0001 only (itself on accounts.0003).

Reverse: drops the trigger and its function, then the table (configuration, not history). A
reverse never reaches this while deals reference a type: ``deals.0001`` depends on this
migration, so it reverses first, and it refuses while any deal exists.
"""

import django.db.models.deletion
import django.db.models.functions.text
import uuid
from django.db import migrations, models


GUARD_FUNCTION = """
CREATE FUNCTION "deal_settings_dealtype_guard"() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION USING MESSAGE = 'deal types are never deleted; disable or remove them instead',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.company_id IS DISTINCT FROM OLD.company_id
        OR NEW.key IS DISTINCT FROM OLD.key
        OR NEW.is_builtin IS DISTINCT FROM OLD.is_builtin THEN
        RAISE EXCEPTION USING MESSAGE = 'a deal type''s company, key and built-in flag never change',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$fn$;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
        ("deal_settings", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="DealType",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("key", models.SlugField(max_length=64)),
                ("label", models.CharField(max_length=100)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("is_builtin", models.BooleanField(default=False)),
                ("is_enabled", models.BooleanField(default=True)),
                ("removed_at", models.DateTimeField(blank=True, null=True)),
                ("company", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="accounts.company")),
            ],
            options={
                "ordering": ["position", "label"],
                "indexes": [models.Index(fields=["company", "position"], name="dealset_dealtype_list_idx")],
                "constraints": [
                    models.UniqueConstraint(fields=("company", "key"), name="deal_settings_dealtype_key_unique"),
                    models.UniqueConstraint(fields=("company", "id"), name="deal_settings_dealtype_company_id_unique"),
                    models.UniqueConstraint(fields=("company", "id", "key"), name="deal_settings_dealtype_id_key_unique"),
                    models.CheckConstraint(condition=models.Q(("key__gt", "")), name="deal_settings_dealtype_key_present"),
                    models.CheckConstraint(
                        condition=models.Q(("label", django.db.models.functions.text.Trim("label")), ("label__gt", "")),
                        name="deal_settings_dealtype_label_trimmed",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("is_builtin", False), ("removed_at__isnull", True), _connector="OR"),
                        name="deal_settings_dealtype_builtin_not_removed",
                    ),
                ],
            },
        ),
        # A deal type row is never deleted, and its identity never changes (DROP TABLE and TRUNCATE
        # do not fire row triggers).
        migrations.RunSQL(
            sql=[
                GUARD_FUNCTION,
                (
                    'CREATE TRIGGER "deal_settings_dealtype_guard_trg" BEFORE UPDATE OR DELETE ON "deal_settings_dealtype" '
                    'FOR EACH ROW EXECUTE FUNCTION "deal_settings_dealtype_guard"();'
                ),
            ],
            reverse_sql=[
                'DROP TRIGGER "deal_settings_dealtype_guard_trg" ON "deal_settings_dealtype";',
                'DROP FUNCTION "deal_settings_dealtype_guard"();',
            ],
        ),
    ]
