"""
Stage L1b-4a.1: ``Contact.version`` and the new naming rule.

Forward:
  1. precheck: every existing contact must satisfy the new rule (a first name, a last name, or an
     organisation name on a Title Co / Attorney record). The old rule accepted an organisation-only
     record of ANY kind; such rows would break the new constraint, so the migration stops and lists
     them (ids only, never names) instead of changing or deleting anything. Fix them by hand (give
     the person a name, or correct the kind) and run it again.
  2. ``version`` (default 1 for every existing row) and its check ``version >= 1``.
  3. the new constraint ``contacts_contact_has_a_name_v2`` is added while the old one still stands
     (every row already passed the precheck), then the old ``contacts_contact_has_a_name`` is removed.

Reverse: refused, changing nothing, while any contact has a last name and no first name or
organisation name (the old rule would reject it). Otherwise the old rule comes back and ``version``
is dropped (the counter is only a concurrency token; losing it loses no data).
"""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
from django.db.models import Q

COMPANY_ONLY_KINDS = ["title_company", "attorney"]  # frozen copy of contacts.models.COMPANY_ONLY_KINDS
NEW_RULE = ~Q(first_name="") | ~Q(last_name="") | (~Q(company_name="") & Q(kind__in=COMPANY_ONLY_KINDS))
OLD_RULE = ~Q(first_name="") | ~Q(company_name="")
SHOWN = 20


def nothing(apps, schema_editor):
    pass


def _ids(queryset):
    ids = [str(pk) for pk in queryset.order_by("pk").values_list("pk", flat=True)[:SHOWN]]
    return ", ".join(ids)


def precheck_new_rule(apps, schema_editor):
    Contact = apps.get_model("contacts", "Contact")
    bad = Contact.objects.using(schema_editor.connection.alias).exclude(NEW_RULE)
    count = bad.count()
    if count:
        raise RuntimeError(
            f"contacts.0002 stopped: {count} contact(s) would break the new naming rule (an organisation-only "
            f"record is allowed only for kinds {COMPANY_ONLY_KINDS}). First ids: {_ids(bad)}. Give each a first or "
            "last name, or correct its kind, then migrate again. Nothing was changed."
        )


def refuse_reverse_while_last_name_only(apps, schema_editor):
    Contact = apps.get_model("contacts", "Contact")
    bad = Contact.objects.using(schema_editor.connection.alias).exclude(OLD_RULE)
    count = bad.count()
    if count:
        raise IrreversibleError(
            f"Cannot roll back contacts.0002: {count} contact(s) have only a last name, which the old rule "
            f"refuses. First ids: {_ids(bad)}. Stay on contacts.0002 or later. Nothing was changed."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("contacts", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(precheck_new_rule, nothing),
        migrations.AddField(
            model_name="contact",
            name="version",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(condition=Q(version__gte=1), name="contacts_contact_version_positive"),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(condition=NEW_RULE, name="contacts_contact_has_a_name_v2"),
        ),
        migrations.RemoveConstraint(
            model_name="contact",
            name="contacts_contact_has_a_name",
        ),
        # Runs first in reverse: no row the old rule would refuse may exist.
        migrations.RunPython(nothing, refuse_reverse_while_last_name_only),
    ]
