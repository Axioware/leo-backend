"""
Give existing companies the default job roles they are missing (Stage 11.0 backfill).

New companies get them when they are created (``provision_workspace`` and the Django admin);
companies created before that need this command once. Dry run unless --apply.

  manage.py seed_default_job_roles                          plan for every company
  manage.py seed_default_job_roles --company acme-homes     plan for one company
  manage.py seed_default_job_roles --apply                  write

Every company is included, whatever its status (trial, active or suspended): roles are
configuration and a suspension can be lifted. Per default role the report says:

  create         missing (neither its slug nor its name is used): created with --apply
  present        a role with its slug exists (its name may have been edited)
  inactive       a role with its slug exists but was deactivated: left deactivated
  name_conflict  the slug is free but another role has the name: left alone

It only ever adds roles. It never renames, reactivates or deletes one, never touches custom
roles and never assigns a role to anybody. Running it again changes nothing. Each company is
its own transaction through ``apps.accounts.services.ensure_default_job_roles`` (company row
locked first, retried on deadlock).
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import Company, JobRole
from apps.accounts.services import (
    DEFAULT_ROLE_CREATED,
    DEFAULT_ROLE_MISSING,
    ensure_default_job_roles,
    plan_default_job_roles,
)

LABELS = {DEFAULT_ROLE_MISSING: "create", DEFAULT_ROLE_CREATED: "created"}


class Command(BaseCommand):
    help = "Add the default job roles that existing companies are missing (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--company", metavar="SLUG", help="Only this company (by slug).")
        parser.add_argument("--apply", action="store_true", help="Write the change (default: dry run).")

    def handle(self, *args, company, apply, **options):
        companies = Company.objects.order_by("slug")
        if company is not None:
            companies = companies.filter(slug=company)
            if not companies.exists():
                raise CommandError("No company with that slug. Nothing changed.")
        names = dict(JobRole.DEFAULT_ROLES)
        totals = {}
        for row in companies.only("pk", "slug", "status"):
            states = ensure_default_job_roles(row.pk) if apply else plan_default_job_roles(row.pk)
            self.stdout.write(f"{row.slug} ({row.status})")
            for slug, state in states.items():
                label = LABELS.get(state, state)
                totals[label] = totals.get(label, 0) + 1
                self.stdout.write(f"  {label:<14}{slug} ({names[slug]})")
        summary = ", ".join(f"{n} {label}" for label, n in sorted(totals.items())) or "no companies"
        self.stdout.write(f"= {summary}")
        self.stdout.write("Applied." if apply else "Dry run: nothing changed.")
