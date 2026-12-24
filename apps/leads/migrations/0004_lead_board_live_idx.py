"""
Stage D2.0: one partial index for the Kanban board reads. Additive only: no data is touched.

  leads_lead_board_live_idx ON leads_lead
      (company_id, board_id, stage_id, created_at DESC, number DESC)
      WHERE archived_at IS NULL AND deleted_at IS NULL

It serves the grouped column counts, the first-50-per-column window and the Newest-first keyset
pages (``apps.leads.board``). The existing ``leads_lead_board_stage_idx`` (company, board, stage)
is kept: it covers archived and deleted leads, the lead list's board / stage filters and the
composite stage foreign key, none of which the partial index can serve.

Reverse: drops the index.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("leads", "0003_leadcontact_roles_side_label"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="lead",
            index=models.Index(
                condition=models.Q(("archived_at__isnull", True), ("deleted_at__isnull", True)),
                fields=["company", "board", "stage", "-created_at", "-number"],
                name="leads_lead_board_live_idx",
            ),
        ),
    ]
