"""
Stage D2.2c-1: the company's move-form option lists. Additive: three new tables (cold and dead
reasons, cancellation categories, cancellation reasons), their constraints and indexes, and one
composite foreign key keeping a cancellation reason's category in the reason's own company. No
existing table or row is touched, and no option is seeded here (new companies are seeded by
``provision_workspace`` / the Django admin; existing ones by ``seed_default_move_options``).

Depends on accounts.0003 only: that is where ``company`` became the FK target used here, and a
minimal dependency keeps rollbacks of later accounts or leads migrations from reversing this app
(the precedent is availability.0001).

Reverse: drops the composite foreign key, then the three tables (and any options in them; they
are configuration, not audit history).
"""

import django.db.models.deletion
import django.db.models.functions.text
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("accounts", "0003_companymembership_access_level_jobrole_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="CancellationCategory",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("key", models.SlugField(max_length=64)),
                ("label", models.CharField(max_length=100)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("is_builtin", models.BooleanField(default=False)),
                ("is_enabled", models.BooleanField(default=True)),
                ("company", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="accounts.company")),
            ],
            options={
                "verbose_name_plural": "cancellation categories",
                "ordering": ["position", "label"],
                "indexes": [models.Index(fields=["company", "position"], name="dealset_category_list_idx")],
                "constraints": [
                    models.UniqueConstraint(fields=("company", "key"), name="deal_settings_category_key_unique"),
                    models.UniqueConstraint(fields=("company", "id"), name="deal_settings_category_company_id_unique"),
                    models.CheckConstraint(condition=models.Q(("key__gt", "")), name="deal_settings_category_key_present"),
                    models.CheckConstraint(
                        condition=models.Q(("label", django.db.models.functions.text.Trim("label")), ("label__gt", "")),
                        name="deal_settings_category_label_trimmed",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="CancellationReason",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("key", models.SlugField(max_length=64)),
                ("label", models.CharField(max_length=100)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("requires_note", models.BooleanField(default=False)),
                ("is_builtin", models.BooleanField(default=False)),
                ("is_enabled", models.BooleanField(default=True)),
                ("category", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="reasons", to="deal_settings.cancellationcategory")),
                ("company", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="accounts.company")),
            ],
            options={
                "ordering": ["category", "position", "label"],
                "indexes": [models.Index(fields=["category", "position"], name="dealset_creason_list_idx")],
                "constraints": [
                    models.UniqueConstraint(fields=("category", "key"), name="deal_settings_creason_category_key_unique"),
                    models.UniqueConstraint(fields=("company", "id"), name="deal_settings_creason_company_id_unique"),
                    models.CheckConstraint(condition=models.Q(("key__gt", "")), name="deal_settings_creason_key_present"),
                    models.CheckConstraint(
                        condition=models.Q(("label", django.db.models.functions.text.Trim("label")), ("label__gt", "")),
                        name="deal_settings_creason_label_trimmed",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MoveReason",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("kind", models.CharField(choices=[("cold", "Cold reason"), ("dead", "Dead reason")], max_length=10)),
                ("key", models.SlugField(max_length=64)),
                ("label", models.CharField(max_length=100)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("is_builtin", models.BooleanField(default=False)),
                ("is_enabled", models.BooleanField(default=True)),
                ("company", models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="accounts.company")),
            ],
            options={
                "ordering": ["kind", "position", "label"],
                "indexes": [models.Index(fields=["company", "kind", "position"], name="dealset_reason_list_idx")],
                "constraints": [
                    models.UniqueConstraint(fields=("company", "kind", "key"), name="deal_settings_reason_kind_key_unique"),
                    models.UniqueConstraint(fields=("company", "id"), name="deal_settings_reason_company_id_unique"),
                    models.CheckConstraint(condition=models.Q(("kind__in", ["cold", "dead"])), name="deal_settings_reason_kind_valid"),
                    models.CheckConstraint(condition=models.Q(("key__gt", "")), name="deal_settings_reason_key_present"),
                    models.CheckConstraint(
                        condition=models.Q(("label", django.db.models.functions.text.Trim("label")), ("label__gt", "")),
                        name="deal_settings_reason_label_trimmed",
                    ),
                ],
            },
        ),
        # A cancellation reason's category is always in the reason's own company.
        migrations.RunSQL(
            sql=(
                'ALTER TABLE "deal_settings_cancellationreason" ADD CONSTRAINT "deal_settings_creason_company_category_fk" '
                'FOREIGN KEY ("company_id", "category_id") REFERENCES "deal_settings_cancellationcategory" ("company_id", "id");'
            ),
            reverse_sql='ALTER TABLE "deal_settings_cancellationreason" DROP CONSTRAINT "deal_settings_creason_company_category_fk";',
        ),
    ]
