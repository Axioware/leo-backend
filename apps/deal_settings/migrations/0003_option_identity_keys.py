"""
Stage D2.2c-2 Phase 2: two additive unique keys on the move-form options, the targets of the gate
record's composite foreign keys (``leads.0005``). No row is touched; no column changes.

* ``deal_settings_reason_id_kind_unique`` on ``deal_settings_movereason (company_id, id, kind)``:
  a gate record's cold or dead reason is in its company AND of the gate's kind.
* ``deal_settings_creason_category_id_unique`` on
  ``deal_settings_cancellationreason (company_id, category_id, id)``: a gate record's cancellation
  reason is in its company AND in the record's category.

Both are supersets of the existing ``(company, id)`` keys, so existing rows always satisfy them.
Reverse: drops the two constraints (``leads.0005``, which uses them, is reversed first).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("deal_settings", "0002_dealtype"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="movereason",
            constraint=models.UniqueConstraint(fields=("company", "id", "kind"), name="deal_settings_reason_id_kind_unique"),
        ),
        migrations.AddConstraint(
            model_name="cancellationreason",
            constraint=models.UniqueConstraint(
                fields=("company", "category", "id"), name="deal_settings_creason_category_id_unique",
            ),
        ),
    ]
