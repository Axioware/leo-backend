"""
Stage D2.2c-3 H5: the company's hand-off defaults (default Dispo, default TC). Additive: one new
table ``deal_settings_handoffdefaults``, its unique company constraint, and two composite foreign
keys keeping both defaults in the row's own company. No existing table or row is touched, and no
row is created: a company without a row has no defaults (no backfill).

Composite foreign keys (immediate, MATCH SIMPLE, NO ACTION; a NULL default skips its check):

* ``(company_id, dispo_id) -> accounts_companymembership(company_id, id)``;
* ``(company_id, tc_id) -> accounts_companymembership(company_id, id)``.

Depends on accounts.0003 (memberships' ``(company, id)`` key) and deal_settings.0003.

Reverse: drops the composite keys, then the table (its rows are settings, not history).
"""

import django.db.models.deletion
import uuid
from django.db import migrations, models


def composite_foreign_key(name, columns, parent, parent_columns):
    cols = ", ".join(f'"{c}"' for c in columns)
    parent_cols = ", ".join(f'"{c}"' for c in parent_columns)
    return migrations.RunSQL(
        sql=(
            f'ALTER TABLE "deal_settings_handoffdefaults" ADD CONSTRAINT "{name}" '
            f'FOREIGN KEY ({cols}) REFERENCES "{parent}" ({parent_cols});'
        ),
        reverse_sql=f'ALTER TABLE "deal_settings_handoffdefaults" DROP CONSTRAINT "{name}";',
    )


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
        ("deal_settings", "0003_option_identity_keys"),
    ]

    operations = [
        migrations.CreateModel(
            name="HandoffDefaults",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "company",
                    models.ForeignKey(
                        db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+",
                        to="accounts.company",
                    ),
                ),
                (
                    "dispo",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+",
                        to="accounts.companymembership",
                    ),
                ),
                (
                    "tc",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+",
                        to="accounts.companymembership",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "handoff defaults",
                "constraints": [
                    models.UniqueConstraint(fields=("company",), name="deal_settings_handoffdefaults_company_unique"),
                ],
            },
        ),
        composite_foreign_key(
            "deal_settings_handoffdefaults_company_dispo_fk",
            ["company_id", "dispo_id"],
            "accounts_companymembership",
            ["company_id", "id"],
        ),
        composite_foreign_key(
            "deal_settings_handoffdefaults_company_tc_fk",
            ["company_id", "tc_id"],
            "accounts_companymembership",
            ["company_id", "id"],
        ),
    ]
