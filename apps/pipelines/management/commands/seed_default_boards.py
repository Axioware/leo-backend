"""
Give existing companies the default boards and stages they are missing (Stage L1a backfill).

New companies get them when they are created (``provision_workspace`` and the Django admin);
companies created before Stage L1a need this command once. Dry run unless --apply.

  manage.py seed_default_boards                          plan for every company
  manage.py seed_default_boards --company acme-homes     plan for one company
  manage.py seed_default_boards --apply                  write

Every company is included, whatever its status. A board is missing when no board of the company
has its key; a missing board is created with all its default stages. A board that exists is left
exactly as it is (its stages are never re-added, renamed or reordered). Running it again changes
nothing. Each company is its own transaction (company row locked first, retried on deadlock).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import Company
from apps.pipelines.defaults import ensure_default_boards, plan_default_boards


class Command(BaseCommand):
    help = "Add the default boards and stages that existing companies are missing (dry run unless --apply)."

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
            keys = ensure_default_boards(row.pk) if apply else plan_default_boards(row.pk)
            total += len(keys)
            label = "created" if apply else "create"
            self.stdout.write(f"{row.slug} ({row.status}): " + (", ".join(f"{label} {k}" for k in keys) or "nothing missing"))
        self.stdout.write(f"= {total} board(s) {'created' if apply else 'to create'}")
        self.stdout.write("Applied." if apply else "Dry run: nothing changed.")
