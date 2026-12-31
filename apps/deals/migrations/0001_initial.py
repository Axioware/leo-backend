"""
Stage D2.2c-2 Phase 1: deals (a lead's contract attempts). Additive: one new table, its checks,
the partial unique index ``deals_deal_one_open_per_lead`` (at most one open deal per lead), three
composite foreign keys keeping every relation in the deal's own company, and the PostgreSQL
trigger ``deals_deal_guard`` preserving deal history. No existing table or row is touched.

Composite foreign keys (immediate, MATCH SIMPLE, NO ACTION; a NULL ``opened_by_id`` skips its check):

* ``(company_id, lead_id) -> leads_lead(company_id, id)``;
* ``(company_id, deal_type_id, deal_type_key) -> deal_settings_dealtype(company_id, id, key)``:
  the copied key always equals the type's key, and a referenced type's key cannot change;
* ``(company_id, opened_by_id) -> accounts_companymembership(company_id, id)``.

Depends on leads.0001 (the lead table and its ``(company, id)`` key), deal_settings.0002 (deal
types and their ``(company, id, key)`` key) and accounts.0003 (memberships' ``(company, id)`` key).

Reverse: refused while any deal exists (the guard is the LAST forward operation, so it runs
FIRST in reverse and nothing is dropped); otherwise drops the trigger, the composite keys and the
table.
"""

import django.db.models.deletion
import django.utils.timezone
import uuid
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def nothing(apps, schema_editor):
    pass


def refuse_while_rows_exist(apps, schema_editor):
    count = apps.get_model("deals", "Deal").objects.using(schema_editor.connection.alias).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back deals.0001: {count} deal(s) exist. Reversing would drop the leads' "
            "contract history. Stay on deals.0001 or later. Nothing was changed."
        )


def composite_foreign_key(name, columns, parent, parent_columns):
    cols = ", ".join(f'"{c}"' for c in columns)
    parent_cols = ", ".join(f'"{c}"' for c in parent_columns)
    return migrations.RunSQL(
        sql=f'ALTER TABLE "deals_deal" ADD CONSTRAINT "{name}" FOREIGN KEY ({cols}) REFERENCES "{parent}" ({parent_cols});',
        reverse_sql=f'ALTER TABLE "deals_deal" DROP CONSTRAINT "{name}";',
    )


GUARD_FUNCTION = """
CREATE FUNCTION "deals_deal_guard"() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION USING MESSAGE = 'deals are never deleted; cancel or close them instead',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.company_id IS DISTINCT FROM OLD.company_id
        OR NEW.lead_id IS DISTINCT FROM OLD.lead_id
        OR NEW.opened_at IS DISTINCT FROM OLD.opened_at THEN
        RAISE EXCEPTION USING MESSAGE = 'a deal''s company, lead and opened_at never change',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF OLD.status <> 'open' AND (
        NEW.status IS DISTINCT FROM OLD.status
        OR NEW.deal_type_id IS DISTINCT FROM OLD.deal_type_id
        OR NEW.deal_type_key IS DISTINCT FROM OLD.deal_type_key
        OR NEW.cancelled_at IS DISTINCT FROM OLD.cancelled_at
        OR NEW.closed_at IS DISTINCT FROM OLD.closed_at) THEN
        RAISE EXCEPTION USING MESSAGE = 'a cancelled or closed deal keeps its status, type and closing time',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$fn$;
"""


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
        ("deal_settings", "0002_dealtype"),
        ("leads", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="Deal",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deal_type_key", models.SlugField(max_length=64)),
                (
                    "status",
                    models.CharField(
                        choices=[("open", "Open"), ("cancelled", "Cancelled"), ("closed", "Closed")],
                        default="open",
                        max_length=16,
                    ),
                ),
                ("contract_price", models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)),
                ("listed_at", models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)),
                ("projected_fee", models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)),
                ("scheduled_closing_date", models.DateField(blank=True, null=True)),
                ("contract_sent_on", models.DateField(blank=True, null=True)),
                ("listing_agreement_sent_on", models.DateField(blank=True, null=True)),
                ("opened_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("cancelled_at", models.DateTimeField(blank=True, null=True)),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                ("version", models.PositiveIntegerField(default=1)),
                ("company", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="accounts.company")),
                ("deal_type", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to="deal_settings.dealtype")),
                ("lead", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="deals", to="leads.lead")),
                (
                    "opened_by",
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+",
                        to="accounts.companymembership",
                    ),
                ),
            ],
            options={
                "ordering": ["-opened_at"],
                "indexes": [
                    models.Index(fields=["company", "lead", "opened_at"], name="deals_deal_lead_idx"),
                    models.Index(fields=["company", "status"], name="deals_deal_status_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(fields=("company", "id"), name="deals_deal_company_id_unique"),
                    models.UniqueConstraint(
                        condition=models.Q(("status", "open")), fields=("lead",), name="deals_deal_one_open_per_lead"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("cancelled_at__isnull", True), ("closed_at__isnull", True), ("status", "open")),
                            models.Q(("cancelled_at__isnull", False), ("closed_at__isnull", True), ("status", "cancelled")),
                            models.Q(("cancelled_at__isnull", True), ("closed_at__isnull", False), ("status", "closed")),
                            _connector="OR",
                        ),
                        name="deals_deal_status_timestamps",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("cancelled_at__isnull", True), ("cancelled_at__gte", models.F("opened_at")), _connector="OR"
                        ),
                        name="deals_deal_cancelled_after_opened",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("closed_at__isnull", True), ("closed_at__gte", models.F("opened_at")), _connector="OR"
                        ),
                        name="deals_deal_closed_after_opened",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("deal_type_key__in", ["retail_listing"]),
                                ("contract_price__isnull", True),
                                ("contract_sent_on__isnull", True),
                            ),
                            models.Q(
                                models.Q(("deal_type_key__in", ["retail_listing"]), _negated=True),
                                ("listed_at__isnull", True),
                                ("listing_agreement_sent_on__isnull", True),
                            ),
                            _connector="OR",
                        ),
                        name="deals_deal_fields_by_type",
                    ),
                    models.CheckConstraint(condition=models.Q(("deal_type_key__gt", "")), name="deals_deal_type_key_present"),
                    models.CheckConstraint(
                        condition=models.Q(("contract_price__isnull", True), ("contract_price__gte", 0), _connector="OR"),
                        name="deals_deal_contract_price_non_negative",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("listed_at__isnull", True), ("listed_at__gte", 0), _connector="OR"),
                        name="deals_deal_listed_at_non_negative",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("projected_fee__isnull", True), ("projected_fee__gte", 0), _connector="OR"),
                        name="deals_deal_projected_fee_non_negative",
                    ),
                    models.CheckConstraint(condition=models.Q(("version__gte", 1)), name="deals_deal_version_positive"),
                ],
            },
        ),
        composite_foreign_key("deals_deal_company_lead_fk", ["company_id", "lead_id"], "leads_lead", ["company_id", "id"]),
        composite_foreign_key(
            "deals_deal_company_type_key_fk",
            ["company_id", "deal_type_id", "deal_type_key"],
            "deal_settings_dealtype",
            ["company_id", "id", "key"],
        ),
        composite_foreign_key(
            "deals_deal_company_opened_by_fk",
            ["company_id", "opened_by_id"],
            "accounts_companymembership",
            ["company_id", "id"],
        ),
        migrations.RunSQL(
            sql=[
                GUARD_FUNCTION,
                (
                    'CREATE TRIGGER "deals_deal_guard_trg" BEFORE UPDATE OR DELETE ON "deals_deal" '
                    'FOR EACH ROW EXECUTE FUNCTION "deals_deal_guard"();'
                ),
            ],
            reverse_sql=[
                'DROP TRIGGER "deals_deal_guard_trg" ON "deals_deal";',
                'DROP FUNCTION "deals_deal_guard"();',
            ],
        ),
        # LAST forward operation, so it runs FIRST in reverse: refuse before anything is dropped.
        migrations.RunPython(nothing, refuse_while_rows_exist),
    ]
