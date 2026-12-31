"""
Stage D2.3b-1: ``Lead.offer_pct`` (Offer %, a percentage of ARV stored independently; three decimal
places; no range check, LEO's save-time rule is unobserved). Additive and nullable; no row is
touched.

Reverse: refused while any lead holds an Offer % (dropping the column would lose it).
"""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def nothing(apps, schema_editor):
    pass


def refuse_while_values_exist(apps, schema_editor):
    Lead = apps.get_model("leads", "Lead")
    count = Lead.objects.using(schema_editor.connection.alias).filter(offer_pct__isnull=False).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back leads.0006: {count} lead(s) hold an Offer %. Reversing would drop it. "
            "Stay on leads.0006 or later. Nothing was changed."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("leads", "0005_leadgaterecord"),
    ]

    operations = [
        migrations.AddField(
            model_name="lead",
            name="offer_pct",
            field=models.DecimalField(blank=True, decimal_places=3, max_digits=9, null=True),
        ),
        migrations.RunPython(nothing, refuse_while_values_exist),
    ]
