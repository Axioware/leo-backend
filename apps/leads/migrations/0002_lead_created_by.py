"""
Stage L1a: ``Lead.created_by``, the member who created the lead (attribution, not a seat).

Adds the nullable column, an index for the own-scope rule (company, created_by), and the
composite foreign key ``(company_id, created_by_id) -> accounts_companymembership(company_id, id)``
so PostgreSQL refuses a creator from another company. Existing leads keep NULL (none exist outside
test databases when this was written).

Reversing would drop who created each lead, so it is refused while any lead has a creator.
"""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

FOREIGN_KEY = "leads_lead_company_created_by_fk"


def nothing(apps, schema_editor):
    pass


def refuse_while_creators_exist(apps, schema_editor):
    alias = schema_editor.connection.alias
    count = apps.get_model("leads", "Lead").objects.using(alias).filter(created_by__isnull=False).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back leads.0002: {count} lead(s) record their creator. Reversing would drop "
            "that attribution. Stay on leads.0002 or later. Nothing was changed."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="lead",
            name="created_by",
            field=models.ForeignKey(
                blank=True, db_index=False, null=True, on_delete=models.deletion.PROTECT,
                related_name="+", to="accounts.companymembership",
            ),
        ),
        migrations.AddIndex(
            model_name="lead",
            index=models.Index(fields=["company", "created_by"], name="leads_lead_created_by_idx"),
        ),
        migrations.RunSQL(
            sql=(
                f'ALTER TABLE "leads_lead" ADD CONSTRAINT "{FOREIGN_KEY}" '
                'FOREIGN KEY ("company_id", "created_by_id") '
                'REFERENCES "accounts_companymembership" ("company_id", "id");'
            ),
            reverse_sql=f'ALTER TABLE "leads_lead" DROP CONSTRAINT "{FOREIGN_KEY}";',
        ),
        # Runs first in reverse: no creator attribution may be lost by a rollback.
        migrations.RunPython(nothing, refuse_while_creators_exist),
    ]
