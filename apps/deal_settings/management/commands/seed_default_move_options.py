"""
Give existing companies the default move-form options they are missing (Stage D2.2c-1 backfill).

New companies get them when they are created (``provision_workspace`` and the Django admin);
companies created before D2.2c-1 need this command once. Dry run unless --apply.

  manage.py seed_default_move_options                          plan for every company
  manage.py seed_default_move_options --company acme-homes     plan for one company
  manage.py seed_default_move_options --apply                  write

Every company is included, whatever its status. Only missing options are added (by key); a
cancellation category that exists keeps exactly the reasons it has. Nothing is renamed,
reordered, re-enabled or deleted, so running it again changes nothing. Each company is its own
transaction (company row locked first, retried on deadlock).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import Company
from apps.deal_settings.defaults import ensure_default_move_options, plan_default_move_options


class Command(BaseCommand):
    help = "Add the default move-form options that existing companies are missing (dry run unless --apply)."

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
            items = ensure_default_move_options(row.pk) if apply else plan_default_move_options(row.pk)
            total += len(items)
            label = "created" if apply else "create"
            self.stdout.write(f"{row.slug} ({row.status}): " + (", ".join(f"{label} {i}" for i in items) or "nothing missing"))
        self.stdout.write(f"= {total} option(s) {'created' if apply else 'to create'}")
        self.stdout.write("Applied." if apply else "Dry run: nothing changed.")
