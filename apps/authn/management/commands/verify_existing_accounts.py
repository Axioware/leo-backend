"""
Deliberately mark existing accounts as email-verified.

Email verification is NOT a login requirement: invited and existing accounts sign in
without it. Accounts that existed before Stage 10 (development superusers, for example)
simply have no verification recorded. This command is the documented, deliberate way to
record it for named accounts, should that ever be wanted. It never runs on its own, never
touches passwords, ``is_active`` or the staff/superuser flags, and refuses to verify
"everyone".

  manage.py verify_existing_accounts                         # dry run: lists unverified accounts
  manage.py verify_existing_accounts --email a@x.com --apply
  manage.py verify_existing_accounts --all-superusers --apply
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.managers import normalize_email
from apps.accounts.models import User


class Command(BaseCommand):
    help = "List unverified active accounts, or verify the ones you name (--apply)."

    def add_arguments(self, parser):
        parser.add_argument("--email", action="append", default=[], help="Account to verify (repeatable).")
        parser.add_argument("--all-superusers", action="store_true", help="Every unverified active superuser.")
        parser.add_argument("--apply", action="store_true", help="Write the change (default: dry run).")

    def handle(self, *args, email, all_superusers, apply, **options):
        unverified = User.objects.filter(is_active=True, email_verified_at__isnull=True)
        if not email and not all_superusers:
            if apply:
                raise CommandError("Name the accounts: use --email (repeatable) and/or --all-superusers.")
            self.stdout.write(f"{unverified.count()} unverified active account(s):")
            for address in unverified.order_by("email").values_list("email", flat=True):
                self.stdout.write(f"  {address}")
            self.stdout.write("Dry run: nothing changed.")
            return
        emails = [normalize_email(e) for e in email]
        selected = unverified.none()
        if emails:
            selected = selected | unverified.filter(email__in=emails)
        if all_superusers:
            selected = selected | unverified.filter(is_superuser=True)
        missing = sorted(set(emails) - set(selected.values_list("email", flat=True)))
        if missing:
            raise CommandError(
                "Not an unverified active account: " + ", ".join(missing) + ". Nothing changed."
            )
        pks = list(selected.values_list("pk", flat=True))
        for address in selected.order_by("email").values_list("email", flat=True):
            self.stdout.write(f"  {address}")
        if not apply:
            self.stdout.write(f"Dry run: {len(pks)} account(s) would be verified. Nothing changed.")
            return
        with transaction.atomic():
            done = User.objects.filter(pk__in=pks, email_verified_at__isnull=True).update(
                email_verified_at=timezone.now()
            )
        self.stdout.write(self.style.SUCCESS(f"Verified {done} account(s)."))
