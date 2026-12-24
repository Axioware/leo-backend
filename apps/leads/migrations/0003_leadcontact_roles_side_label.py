"""
Stage L1b-4a.1: LEO's contact roles on a deal, and the deal-specific "side" and "label".

Forward:
  1. precheck: every ``LeadContact.role`` must be a known value (the L1a roles or the new ones).
     Anything else stops the migration with the offending values and link ids; nothing is changed.
  2. ``side`` ("" = not set) and ``label`` ("" = none) are added; existing links get "".
  3. the role check is replaced, and the legacy roles are converted IN PLACE (no row is deleted):
       co_owner       -> family
       representative -> other
     Every converted link gets an append-only ``LeadEvent`` on its lead (source "system", kind
     ``contact_role_migrated``, data {link, contact, old, new, migration}): the auditable mapping of
     what was converted. The count is printed.
  4. new checks: the role is one of the ten LEO roles; side is "", buyer, seller or both; a side is
     only allowed on realtor, title and attorney; the label is trimmed.
  No primary contact is invented for a deal that has none (no backfill).

Reverse (best effort, refusing rather than losing data): refused, changing nothing, while any link
has a side or label (dropping the columns would lose them) or a role that cannot be mapped back:
a role L1a did not have (family, realtor, title, buyer, attorney, photographer, repairs, jv) is
mapped back only when this migration's own event shows it was converted from a legacy role.
Otherwise the converted roles are restored from those events and the old check comes back. The
events themselves stay (``LeadEvent`` is append-only).
"""

import django.db.models.functions.text
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
from django.db.models import Q

MIGRATION = "leads.0003"
EVENT_KIND = "contact_role_migrated"
OLD_ROLES = ["seller", "co_owner", "representative", "other"]
NEW_ROLES = ["seller", "family", "realtor", "title", "buyer", "attorney", "photographer", "repairs", "jv", "other"]
CONVERSION = {"co_owner": "family", "representative": "other"}
ROLES_WITH_SIDE = ["realtor", "title", "attorney"]
OLD_CHOICES = [("seller", "Seller"), ("co_owner", "Co-owner"), ("representative", "Representative"), ("other", "Other")]
NEW_CHOICES = [
    ("seller", "Seller"), ("family", "Family or friend"), ("realtor", "Realtor"), ("title", "Title co."),
    ("buyer", "Buyer"), ("attorney", "Attorney"), ("photographer", "Photographer"), ("repairs", "Repairs"),
    ("jv", "JV partner"), ("other", "Other"),
]
SHOWN = 20


def nothing(apps, schema_editor):
    pass


def precheck_roles(apps, schema_editor):
    LeadContact = apps.get_model("leads", "LeadContact")
    known = set(OLD_ROLES) | set(NEW_ROLES)
    bad = LeadContact.objects.using(schema_editor.connection.alias).exclude(role__in=known)
    count = bad.count()
    if count:
        values = sorted(set(bad.values_list("role", flat=True)))
        ids = ", ".join(str(pk) for pk in bad.order_by("pk").values_list("pk", flat=True)[:SHOWN])
        raise RuntimeError(
            f"{MIGRATION} stopped: {count} lead contact(s) have unexpected role(s) {values}. First ids: {ids}. "
            "Correct them, then migrate again. Nothing was changed."
        )


def convert_legacy_roles(apps, schema_editor):
    alias = schema_editor.connection.alias
    LeadContact = apps.get_model("leads", "LeadContact")
    LeadEvent = apps.get_model("leads", "LeadEvent")
    converted = 0
    for link in LeadContact.objects.using(alias).filter(role__in=list(CONVERSION)).order_by("pk"):
        old, new = link.role, CONVERSION[link.role]
        LeadContact.objects.using(alias).filter(pk=link.pk, role=old).update(role=new)
        LeadEvent.objects.using(alias).create(
            company_id=link.company_id, lead_id=link.lead_id, kind=EVENT_KIND, source="system",
            data={"link": str(link.pk), "contact": str(link.contact_id), "old": old, "new": new, "migration": MIGRATION},
        )
        converted += 1
    if converted:
        print(f"\n  {MIGRATION}: converted {converted} legacy contact role(s); see {EVENT_KIND} events.")


def _restorations(apps, alias):
    """{link id: legacy role} from this migration's own events (the latest event per link)."""
    LeadEvent = apps.get_model("leads", "LeadEvent")
    mapping = {}
    events = LeadEvent.objects.using(alias).filter(kind=EVENT_KIND).order_by("created_at", "pk")
    for data in events.values_list("data", flat=True):
        if data.get("migration") == MIGRATION and data.get("old") in CONVERSION:
            mapping[data["link"]] = (data["old"], data["new"])
    return mapping


def refuse_lossy_reverse(apps, schema_editor):
    alias = schema_editor.connection.alias
    LeadContact = apps.get_model("leads", "LeadContact")
    with_side_or_label = LeadContact.objects.using(alias).exclude(side="", label="").count()
    if with_side_or_label:
        raise IrreversibleError(
            f"Cannot roll back {MIGRATION}: {with_side_or_label} lead contact(s) have a side or a label, which "
            "the rollback would drop. Stay on leads.0003 or later. Nothing was changed."
        )
    restorable = _restorations(apps, alias)
    stuck = [
        str(pk) for pk, role in LeadContact.objects.using(alias).exclude(role__in=OLD_ROLES).values_list("pk", "role")
        if restorable.get(str(pk), (None, None))[1] != role
    ]
    if stuck:
        raise IrreversibleError(
            f"Cannot roll back {MIGRATION}: {len(stuck)} lead contact(s) hold a role L1a did not have and that "
            f"this migration did not convert. First ids: {', '.join(sorted(stuck)[:SHOWN])}. Stay on leads.0003 "
            "or later. Nothing was changed."
        )


def restore_legacy_roles(apps, schema_editor):
    alias = schema_editor.connection.alias
    LeadContact = apps.get_model("leads", "LeadContact")
    for link_id, (old, new) in _restorations(apps, alias).items():
        LeadContact.objects.using(alias).filter(pk=link_id, role=new).update(role=old)


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0002_lead_created_by"),
    ]

    operations = [
        migrations.RunPython(precheck_roles, nothing),
        migrations.AddField(
            model_name="leadcontact",
            name="side",
            field=models.CharField(
                blank=True, default="", max_length=10,
                choices=[("buyer", "Buyer side"), ("seller", "Seller side"), ("both", "Both sides")],
            ),
        ),
        migrations.AddField(
            model_name="leadcontact",
            name="label",
            field=models.CharField(blank=True, default="", max_length=60),
        ),
        migrations.RemoveConstraint(
            model_name="leadcontact",
            name="leads_lc_role_valid",
        ),
        migrations.AlterField(
            model_name="leadcontact",
            name="role",
            field=models.CharField(choices=NEW_CHOICES, default="seller", max_length=20),
        ),
        migrations.RunPython(convert_legacy_roles, restore_legacy_roles),
        migrations.AddConstraint(
            model_name="leadcontact",
            constraint=models.CheckConstraint(condition=Q(role__in=NEW_ROLES), name="leads_lc_role_valid"),
        ),
        migrations.AddConstraint(
            model_name="leadcontact",
            constraint=models.CheckConstraint(
                condition=Q(side__in=["", "buyer", "seller", "both"]), name="leads_lc_side_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="leadcontact",
            constraint=models.CheckConstraint(
                condition=Q(side="") | Q(role__in=ROLES_WITH_SIDE), name="leads_lc_side_only_for_roles",
            ),
        ),
        migrations.AddConstraint(
            model_name="leadcontact",
            constraint=models.CheckConstraint(
                condition=Q(label=django.db.models.functions.text.Trim("label")), name="leads_lc_label_trimmed",
            ),
        ),
        # Runs first in reverse: nothing may be lost by a rollback.
        migrations.RunPython(nothing, refuse_lossy_reverse),
    ]
