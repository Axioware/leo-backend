"""
Stage D2.2c-2 Phase 2: the gate record (``LeadGateRecord``), what a gated move's form recorded.
Additive: one new table, two unique keys on existing tables, composite foreign keys, and the
existing append-only trigger function attached to the new table. No existing row is touched.

* ``leads_note_company_lead_id_unique`` on ``leads_leadnote (company_id, lead_id, id)`` and
  ``leads_history_company_lead_id_unique`` on ``leads_leadstagehistory (company_id, lead_id, id)``:
  the targets of the record's note and history keys. Adding a constraint is not an UPDATE or
  DELETE, so the history table's append-only trigger is unaffected; both are supersets of the
  primary key, so existing rows always satisfy them.
* ``leads_leadgaterecord`` with its checks, the partial unique ``(company_id, request_id) WHERE
  request_id IS NOT NULL`` (idempotency), and composite foreign keys (immediate, MATCH SIMPLE, NO
  ACTION; a NULL column skips its check):

    (company_id, lead_id)                            -> leads_lead (company_id, id)
    (company_id, lead_id, history_id)                -> leads_leadstagehistory (company_id, lead_id, id)
    (company_id, lead_id, note_id)                   -> leads_leadnote (company_id, lead_id, id)
    (company_id, move_reason_id, move_reason_kind)   -> deal_settings_movereason (company_id, id, kind)
    (company_id, cancellation_category_id)           -> deal_settings_cancellationcategory (company_id, id)
    (company_id, cancellation_category_id, cancellation_reason_id)
                                                     -> deal_settings_cancellationreason (company_id, category_id, id)
    (company_id, deal_id)                            -> deals_deal (company_id, id)
    (company_id, actor_id)                           -> accounts_companymembership (company_id, id)

* Trigger ``leads_leadgaterecord_append_only_trg`` (BEFORE UPDATE OR DELETE) on the existing
  ``leads_append_only()`` function (leads.0001): no new function.

Depends on leads.0004 (the leads chain), deals.0001 (deals and their ``(company, id)`` key) and
deal_settings.0003 (the option keys). Memberships' ``(company, id)`` key is in accounts.0003, an
ancestor of leads.0001.

Reverse: refused while any gate record exists (the guard is the LAST forward operation, so it runs
FIRST in reverse and nothing is dropped); otherwise drops the trigger, the keys and the table.
"""

import django.db.models.deletion
import django.db.models.functions.text
import django.db.models.lookups
import uuid
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

TABLE = "leads_leadgaterecord"


def nothing(apps, schema_editor):
    pass


def refuse_while_rows_exist(apps, schema_editor):
    count = apps.get_model("leads", "LeadGateRecord").objects.using(schema_editor.connection.alias).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back leads.0005: {count} gate record(s) exist. Reversing would drop what the leads' "
            "gated moves recorded. Stay on leads.0005 or later. Nothing was changed."
        )


def composite_foreign_key(name, columns, parent, parent_columns):
    cols = ", ".join(f'"{c}"' for c in columns)
    parent_cols = ", ".join(f'"{c}"' for c in parent_columns)
    return migrations.RunSQL(
        sql=f'ALTER TABLE "{TABLE}" ADD CONSTRAINT "{name}" FOREIGN KEY ({cols}) REFERENCES "{parent}" ({parent_cols});',
        reverse_sql=f'ALTER TABLE "{TABLE}" DROP CONSTRAINT "{name}";',
    )


# name -> (columns, referenced table, referenced columns)
COMPOSITE_FOREIGN_KEYS = {
    "leads_gaterecord_company_lead_fk": (["company_id", "lead_id"], "leads_lead", ["company_id", "id"]),
    "leads_gaterecord_company_history_fk": (
        ["company_id", "lead_id", "history_id"], "leads_leadstagehistory", ["company_id", "lead_id", "id"],
    ),
    "leads_gaterecord_company_note_fk": (["company_id", "lead_id", "note_id"], "leads_leadnote", ["company_id", "lead_id", "id"]),
    "leads_gaterecord_company_reason_kind_fk": (
        ["company_id", "move_reason_id", "move_reason_kind"], "deal_settings_movereason", ["company_id", "id", "kind"],
    ),
    "leads_gaterecord_company_category_fk": (
        ["company_id", "cancellation_category_id"], "deal_settings_cancellationcategory", ["company_id", "id"],
    ),
    "leads_gaterecord_company_creason_fk": (
        ["company_id", "cancellation_category_id", "cancellation_reason_id"], "deal_settings_cancellationreason",
        ["company_id", "category_id", "id"],
    ),
    "leads_gaterecord_company_deal_fk": (["company_id", "deal_id"], "deals_deal", ["company_id", "id"]),
    "leads_gaterecord_company_actor_fk": (["company_id", "actor_id"], "accounts_companymembership", ["company_id", "id"]),
}


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0004_lead_board_live_idx"),
        ("deals", "0001_initial"),
        ("deal_settings", "0003_option_identity_keys"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='LeadGateRecord',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('source', models.CharField(choices=[('api', 'API'), ('django_admin', 'Django admin'), ('system', 'System')], max_length=20)),
                ('gate', models.CharField(choices=[('cold', 'Cold'), ('dead', 'Dead'), ('cancelled', 'Cancelled'), ('under_contract', 'Under Contract')], max_length=20)),
                ('move_reason_kind', models.CharField(blank=True, max_length=10, null=True)),
                ('option_key', models.CharField(blank=True, default='', max_length=64)),
                ('option_label', models.CharField(blank=True, default='', max_length=100)),
                ('category_key', models.CharField(blank=True, default='', max_length=64)),
                ('category_label', models.CharField(blank=True, default='', max_length=100)),
                ('request_id', models.UUIDField(blank=True, null=True)),
                ('request_fingerprint', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['created_at', 'id'],
            },
        ),
        migrations.AddConstraint(
            model_name='leadnote',
            constraint=models.UniqueConstraint(fields=('company', 'lead', 'id'), name='leads_note_company_lead_id_unique'),
        ),
        migrations.AddConstraint(
            model_name='leadstagehistory',
            constraint=models.UniqueConstraint(fields=('company', 'lead', 'id'), name='leads_history_company_lead_id_unique'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='actor',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='accounts.companymembership'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='cancellation_category',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='deal_settings.cancellationcategory'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='cancellation_reason',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='deal_settings.cancellationreason'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='company',
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='accounts.company'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='deal',
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='origin_record', to='deals.deal'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='history',
            field=models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='gate_record', to='leads.leadstagehistory'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='lead',
            field=models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name='gate_records', to='leads.lead'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='move_reason',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='deal_settings.movereason'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='note',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='leads.leadnote'),
        ),
        migrations.AddField(
            model_name='leadgaterecord',
            name='operator',
            field=models.ForeignKey(blank=True, db_index=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddIndex(
            model_name='leadgaterecord',
            index=models.Index(fields=['lead', 'created_at'], name='leads_gaterecord_lead_idx'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(('source__in', ['api', 'django_admin', 'system'])), name='leads_gaterecord_source_valid'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('actor__isnull', False), ('operator__isnull', True), ('source', 'api')), models.Q(('actor__isnull', False), ('operator__isnull', True), ('source', 'django_admin')), models.Q(('actor__isnull', True), ('operator__isnull', False), ('source', 'django_admin')), models.Q(('actor__isnull', True), ('operator__isnull', True), ('source', 'system')), _connector='OR'), name='leads_gaterecord_identity_valid'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(('gate__in', ('cold', 'dead', 'cancelled', 'under_contract'))), name='leads_gaterecord_gate_valid'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cancellation_category__isnull', True), ('cancellation_reason__isnull', True), ('deal__isnull', True), ('gate__in', ['cold', 'dead']), ('move_reason__isnull', False), ('move_reason_kind', models.F('gate'))), models.Q(('cancellation_category__isnull', False), ('deal__isnull', True), ('gate', 'cancelled'), ('move_reason__isnull', True), ('move_reason_kind__isnull', True)), models.Q(('cancellation_category__isnull', True), ('cancellation_reason__isnull', True), ('deal__isnull', False), ('gate', 'under_contract'), ('move_reason__isnull', True), ('move_reason_kind__isnull', True)), _connector='OR'), name='leads_gaterecord_fields_by_gate'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cancellation_reason__isnull', True), ('move_reason__isnull', True), ('option_key', ''), ('option_label', '')), models.Q(models.Q(('move_reason__isnull', False), ('cancellation_reason__isnull', False), _connector='OR'), ('option_key__gt', ''), ('option_label__gt', '')), _connector='OR'), name='leads_gaterecord_option_snapshot'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cancellation_category__isnull', True), ('category_key', ''), ('category_label', '')), models.Q(('cancellation_category__isnull', False), ('category_key__gt', ''), ('category_label__gt', '')), _connector='OR'), name='leads_gaterecord_category_snapshot'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.CheckConstraint(condition=django.db.models.lookups.Exact(django.db.models.functions.text.Length('request_fingerprint'), 64), name='leads_gaterecord_fingerprint_length'),
        ),
        migrations.AddConstraint(
            model_name='leadgaterecord',
            constraint=models.UniqueConstraint(condition=models.Q(('request_id__isnull', False)), fields=('company', 'request_id'), name='leads_gaterecord_company_request_unique'),
        ),
        # Every reference stays in the record's company (and on its lead, its category, its kind).
        *(composite_foreign_key(name, *spec) for name, spec in COMPOSITE_FOREIGN_KEYS.items()),
        # Append-only, with the leads' existing function.
        migrations.RunSQL(
            sql=(
                f'CREATE TRIGGER "{TABLE}_append_only_trg" BEFORE UPDATE OR DELETE ON "{TABLE}" '
                'FOR EACH ROW EXECUTE FUNCTION "leads_append_only"();'
            ),
            reverse_sql=f'DROP TRIGGER "{TABLE}_append_only_trg" ON "{TABLE}";',
        ),
        # Runs first in reverse: no gate record may be lost by a rollback.
        migrations.RunPython(nothing, refuse_while_rows_exist),
    ]
