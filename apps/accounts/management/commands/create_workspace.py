"""
Create a workspace (company) for an EXISTING account, who becomes its first Admin.

The controlled, operator-run path for standing up a customer (LEO workspaces are set up
by the vendor). Everything goes through ``apps.accounts.provisioning``, so the access
services and the audit log are used as for any membership. Dry run unless --apply.

  manage.py create_workspace --owner-email a@x.com --name "Acme Homes"
  manage.py create_workspace --owner-email a@x.com --name "Acme Homes" --timezone America/Chicago --apply
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.managers import normalize_email
from apps.accounts.models import User
from apps.accounts.provisioning import (
    ProvisioningError,
    clean_name,
    clean_timezone,
    provision_workspace,
)


class Command(BaseCommand):
    help = "Create a workspace for an existing account, who becomes its first Admin (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--owner-email", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--timezone", default="UTC")
        parser.add_argument("--apply", action="store_true", help="Write the change (default: dry run).")

    def handle(self, *args, owner_email, name, timezone, apply, **options):
        try:
            name, timezone = clean_name(name), clean_timezone(timezone)
        except ProvisioningError as exc:
            raise CommandError(exc.message) from None
        owner = User.objects.filter(email=normalize_email(owner_email), is_active=True).first()
        if owner is None:
            raise CommandError("No active account with that email. Nothing changed.")
        self.stdout.write(f"Workspace {name!r} ({timezone}), first Admin: {owner.email}")
        if not apply:
            self.stdout.write("Dry run: nothing changed.")
            return
        try:
            workspace = provision_workspace(owner, name, timezone)
        except ProvisioningError as exc:
            raise CommandError(f"{exc.message} Nothing changed.") from None
        self.stdout.write(self.style.SUCCESS(
            f"Created company {workspace.company.pk} ({workspace.company.slug}); "
            f"membership {workspace.membership.pk} is {workspace.membership.status}/{workspace.membership.access_level}."
        ))
