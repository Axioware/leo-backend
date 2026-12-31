"""
Stage D2.3b-1: deal editing. Additive columns plus one trigger relaxation.

* ``buyer_price``, ``revenue`` (the Dispositions figures) and ``under_contract_on`` (the editable
  "Under contract date", distinct from the immutable ``opened_at``) [LEO]; all nullable, with
  non-negative checks on the two amounts [PROP].
* Backfill: each existing deal's ``under_contract_on`` becomes the company's local date of its
  ``opened_at`` (what the hand-off now writes for new deals) [PROP]. No other column is touched.
* ``deals_deal_guard`` is replaced (same name, same trigger): a cancelled or closed deal may now
  change its type (and the copied key, which the composite foreign key keeps equal to the type's
  key) [LEO]. Still refused: deleting a deal; changing its company, lead or ``opened_at``; and,
  once cancelled or closed, changing its status or its cancelled / closed timestamps.

Reverse: refused while any deal holds a value in the new columns (dropping them would lose deal
figures; after the backfill that is every deal). Otherwise the original guard is restored and the
columns are dropped.
"""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
from django.db.models import Q


def nothing(apps, schema_editor):
    pass


def backfill_under_contract_on(apps, schema_editor):
    Deal = apps.get_model("deals", "Deal")
    Company = apps.get_model("accounts", "Company")
    alias = schema_editor.connection.alias
    zones = {}
    for company_id, name in Company.objects.using(alias).values_list("id", "timezone"):
        try:
            zones[company_id] = ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            zones[company_id] = ZoneInfo("UTC")
    for deal_id, company_id, opened_at in (
        Deal.objects.using(alias).filter(under_contract_on__isnull=True).values_list("id", "company_id", "opened_at")
    ):
        local = opened_at.astimezone(zones.get(company_id, ZoneInfo("UTC"))).date()
        Deal.objects.using(alias).filter(pk=deal_id).update(under_contract_on=local)


def refuse_while_values_exist(apps, schema_editor):
    Deal = apps.get_model("deals", "Deal")
    count = Deal.objects.using(schema_editor.connection.alias).filter(
        Q(buyer_price__isnull=False) | Q(revenue__isnull=False) | Q(under_contract_on__isnull=False)
    ).count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back deals.0002: {count} deal(s) hold a buyer price, revenue or under contract "
            "date. Reversing would drop them. Stay on deals.0002 or later. Nothing was changed."
        )


GUARD_BODY = """
CREATE OR REPLACE FUNCTION "deals_deal_guard"() RETURNS trigger LANGUAGE plpgsql AS $fn$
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
        {type_lines}OR NEW.cancelled_at IS DISTINCT FROM OLD.cancelled_at
        OR NEW.closed_at IS DISTINCT FROM OLD.closed_at) THEN
        RAISE EXCEPTION USING MESSAGE = '{message}',
            ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$fn$;
"""

# D2.3b-1: the type is no longer frozen on a cancelled or closed deal.
RELAXED_GUARD = GUARD_BODY.format(
    type_lines="", message="a cancelled or closed deal keeps its status and closing time",
)
# deals.0001's guard, restored on reverse.
ORIGINAL_GUARD = GUARD_BODY.format(
    type_lines=(
        "OR NEW.deal_type_id IS DISTINCT FROM OLD.deal_type_id\n"
        "        OR NEW.deal_type_key IS DISTINCT FROM OLD.deal_type_key\n        "
    ),
    message="a cancelled or closed deal keeps its status, type and closing time",
)


class Migration(migrations.Migration):
    dependencies = [
        ("deals", "0001_initial"),
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="deal",
            name="buyer_price",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True),
        ),
        migrations.AddField(
            model_name="deal",
            name="revenue",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True),
        ),
        migrations.AddField(
            model_name="deal",
            name="under_contract_on",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="deal",
            constraint=models.CheckConstraint(
                condition=Q(buyer_price__isnull=True) | Q(buyer_price__gte=0),
                name="deals_deal_buyer_price_non_negative",
            ),
        ),
        migrations.AddConstraint(
            model_name="deal",
            constraint=models.CheckConstraint(
                condition=Q(revenue__isnull=True) | Q(revenue__gte=0),
                name="deals_deal_revenue_non_negative",
            ),
        ),
        migrations.RunPython(backfill_under_contract_on, nothing),
        migrations.RunSQL(sql=RELAXED_GUARD, reverse_sql=ORIGINAL_GUARD),
        # LAST forward operation, so it runs FIRST in reverse: refuse before anything is dropped.
        migrations.RunPython(nothing, refuse_while_values_exist),
    ]
