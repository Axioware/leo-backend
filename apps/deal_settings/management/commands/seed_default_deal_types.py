"""
Give existing companies the default deal types they are missing (Stage D2.2c-2 Phase 1 backfill).

New companies get them when they are created (``provision_workspace`` and the Django admin);
companies created before D2.2c-2 need this command once. Dry run unless --apply.

  manage.py seed_default_deal_types                          plan for every company
  manage.py seed_default_deal_types --company acme-homes     plan for one company
  manage.py seed_default_deal_types --apply                  write

Every company is included, whatever its status. Only missing types are added (by key); a type
that exists (renamed, reordered, disabled or removed) is left as it is, so running it again changes
nothing. Each company is its own transaction (company row locked first, retried on deadlock).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import Company
from apps.deal_settings.defaults import ensure_default_deal_types, plan_default_deal_types


class Command(BaseCommand):
    help = "Add the default deal types that existing companies are missing (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--company", metavar="SLUG", help="Only this company (by slug).")
        parser.add_argument("--apply", action="store_true", help="Write the change (default: dry run).")

    def handle(self, *args, company, apply, **options):
        companies = Company.objects.order_by("slug")
        if company is not None:
            companies = companies.filter(slug=company)
            if not companies.exists():
                raise CommandError("No company with that slug. Nothing changed.")
        total = 0
        for row in companies.only("pk", "slug", "status"):
            items = ensure_default_deal_types(row.pk) if apply else plan_default_deal_types(row.pk)
            total += len(items)
            label = "created" if apply else "create"
            self.stdout.write(f"{row.slug} ({row.status}): " + (", ".join(f"{label} {i}" for i in items) or "nothing missing"))
        self.stdout.write(f"= {total} deal type(s) {'created' if apply else 'to create'}")
        self.stdout.write("Applied." if apply else "Dry run: nothing changed.")
