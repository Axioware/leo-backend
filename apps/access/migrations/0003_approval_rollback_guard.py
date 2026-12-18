"""
Guard for rolling back ``access.0002``. No schema change.

Migration 0002 added the "approved" audit kind. The audit log is append-only
(ORM guard and PostgreSQL trigger), so approval rows can never be deleted, and
rolling 0002 back would have to restore a check constraint that rejects them.
This migration does nothing going forward. Going backward it runs BEFORE 0002 is
unapplied and refuses, with an explanation, while any approval row exists. It
never deletes or edits audit rows. Nothing is changed when it refuses.
"""

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


def nothing(apps, schema_editor):
    pass


def refuse_while_approvals_exist(apps, schema_editor):
    log = apps.get_model("access", "AccessChangeLog")
    count = log.objects.using(schema_editor.connection.alias).filter(kind="approved").count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back access.0002: {count} 'approved' audit row(s) exist. The audit "
            "log is append-only and those rows must be kept, but the older schema does not "
            "allow them. Stay on access.0002 or later. Nothing was changed."
        )


class Migration(migrations.Migration):
    dependencies = [("access", "0002_changelog_sequence_and_approval")]
    operations = [migrations.RunPython(nothing, refuse_while_approvals_exist)]
