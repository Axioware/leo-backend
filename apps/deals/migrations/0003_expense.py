"""
Stage D2.3b-2: deal expenses. Additive: one new table, its checks and index, a composite foreign key
keeping each expense in its Deal's company, and the PostgreSQL trigger ``deals_expense_guard``. No
existing table or row is touched.

* ``(company_id, deal_id) -> deals_deal(company_id, id)`` (immediate, NO ACTION): an expense can never
  point at another company's Deal (``deals_deal_company_id_unique`` is the target key, deals.0001);
* ``deals_expense_guard`` (BEFORE UPDATE): an expense's company and Deal never change. Deleting an
  expense is allowed [LEO: each row has Delete].

Reverse: refused while any expense exists (the LAST forward operation runs FIRST in reverse, so
nothing is dropped); otherwise drops the trigger, the key and the table.
"""

import django.db.models.deletion
import uuid
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

CATEGORIES = [
    ("rehab", "Rehab"), ("holding", "Holding"), ("acquisition", "Acquisition"), ("marketing", "Marketing"),
    ("dispo", "Dispo"), ("closing_costs", "Closing costs"), ("commission", "Commission"),
    ("buyer_credit", "Buyer credit"), ("seller_credit", "Seller credit"), ("other", "Other"),
]


def nothing(apps, schema_editor):
    pass


def refuse_while_rows_exist(apps, schema_editor):
    count = apps.get_model("deals", "Expense").objects.using(schema_editor.connection.alias).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back deals.0003: {count} expense(s) exist. Reversing would drop them. "
            "Stay on deals.0003 or later. Nothing was changed."
        )


GUARD_FUNCTION = """
CREATE FUNCTION "deals_expense_guard"() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.company_id IS DISTINCT FROM OLD.company_id OR NEW.deal_id IS DISTINCT FROM OLD.deal_id THEN
        RAISE EXCEPTION USING MESSAGE = 'an expense''s company and deal never change',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$fn$;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
        ("deals", "0002_deal_editing"),
    ]

    operations = [
        migrations.CreateModel(
            name="Expense",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("category", models.CharField(choices=CATEGORIES, default="rehab", max_length=20)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=14)),
                ("note", models.TextField(blank=True, default="")),
                ("version", models.PositiveIntegerField(default=1)),
                (
                    "company",
                    models.ForeignKey(
                        db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+",
                        to="accounts.company",
                    ),
                ),
                (
                    "deal",
                    models.ForeignKey(
                        db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="expenses",
                        to="deals.deal",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
                "indexes": [models.Index(fields=["deal", "created_at"], name="deals_expense_deal_idx")],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("category__in", [key for key, _ in CATEGORIES])),
                        name="deals_expense_category_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("amount__gte", 0)), name="deals_expense_amount_non_negative",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("version__gte", 1)), name="deals_expense_version_positive",
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            sql=(
                'ALTER TABLE "deals_expense" ADD CONSTRAINT "deals_expense_company_deal_fk" '
                'FOREIGN KEY ("company_id", "deal_id") REFERENCES "deals_deal" ("company_id", "id");'
            ),
            reverse_sql='ALTER TABLE "deals_expense" DROP CONSTRAINT "deals_expense_company_deal_fk";',
        ),
        migrations.RunSQL(
            sql=[
                GUARD_FUNCTION,
                (
                    'CREATE TRIGGER "deals_expense_guard_trg" BEFORE UPDATE ON "deals_expense" '
                    'FOR EACH ROW EXECUTE FUNCTION "deals_expense_guard"();'
                ),
            ],
            reverse_sql=[
                'DROP TRIGGER "deals_expense_guard_trg" ON "deals_expense";',
                'DROP FUNCTION "deals_expense_guard"();',
            ],
        ),
        # LAST forward operation, so it runs FIRST in reverse: refuse before anything is dropped.
        migrations.RunPython(nothing, refuse_while_rows_exist),
    ]
