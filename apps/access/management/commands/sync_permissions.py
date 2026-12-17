"""
Synchronise the permission catalog (``access_permission``) with the registry.

    manage.py sync_permissions                      apply
    manage.py sync_permissions --check              report drift, write nothing
    manage.py sync_permissions --allow-reactivate   also reactivate retired
                                                    permissions that still have
                                                    dormant overrides

Exit codes: 0 in sync / applied; 1 drift found (--check only);
2 refused (invalid definitions, blocking conditions, tables missing, lock/race).

Run explicitly. It is never triggered by migrate, signals or app start-up.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, OperationalError

from apps.access import catalog_sync as cs

BLOCK_TEXT = {
    cs.DORMANT_OVERRIDES: "dormant overrides would become effective again (needs --allow-reactivate)",
    cs.INCOMPATIBLE_CHANGE: "kind/choices change would invalidate existing overrides",
}


def render(plan):
    """The report, one line per action, sorted by code. Same for --check and a real run."""
    lines = []
    for a in plan.actions:
        if a.kind == cs.CREATE:
            lines.append(f"+ create      {a.code}")
        elif a.kind == cs.UPDATE:
            lines.append(f"~ update      {a.code}  ({', '.join(a.changed)})")
        elif a.kind == cs.RETIRE:
            lines.append(f"- retire      {a.code}  ({a.overrides} override(s) remain, ignored)")
        elif a.kind == cs.REACTIVATE:
            lines.append(f"^ reactivate  {a.code}  ({a.overrides} dormant override(s))")
        elif a.kind == cs.ALREADY_RETIRED:
            lines.append(f"  retired     {a.code}  (already retired)")
        if a.blocked:
            lines.append(f"    BLOCKED: {BLOCK_TEXT[a.blocked]}  [{a.overrides} override(s)]")
        for w in a.warnings:
            lines.append(f"    warning: {w}")
    c = plan.counts()
    lines.append(
        f"= {c[cs.UNCHANGED]} unchanged, {c[cs.CREATE]} to create, {c[cs.UPDATE]} to update, "
        f"{c[cs.RETIRE]} to retire, {c[cs.REACTIVATE]} to reactivate, "
        f"{c[cs.ALREADY_RETIRED]} already retired"
    )
    return lines


class Command(BaseCommand):
    help = "Synchronise the permission catalog with apps.access.registry (never deletes)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check", action="store_true",
            help="Report drift without writing anything. Exit 1 if drift, 2 if blocked/invalid.",
        )
        parser.add_argument(
            "--allow-reactivate", action="store_true",
            help="Allow reactivating retired permissions that still have overrides.",
        )

    def handle(self, *args, **options):
        check = options["check"]
        allow = options["allow_reactivate"]

        if not cs.tables_ready():
            raise CommandError(
                "The access tables do not exist. Apply the access migrations first.",
                returncode=2,
            )
        try:
            if check:
                plan = cs.check(allow_reactivate=allow)
            else:
                plan = cs.sync(allow_reactivate=allow)
        except cs.SyncInvalid as exc:
            raise CommandError(
                "Invalid permission definitions, nothing was changed:\n  - "
                + "\n  - ".join(exc.problems),
                returncode=2,
            ) from None
        except cs.SyncLockTimeout as exc:  # before OperationalError, its base
            raise CommandError(str(exc), returncode=2) from None
        except (IntegrityError, OperationalError) as exc:
            raise CommandError(
                f"The catalog changed or was locked concurrently ({exc.__class__.__name__}); "
                "nothing was changed. Re-run the command.",
                returncode=2,
            ) from None

        for line in render(plan):
            self.stdout.write(line)

        if plan.blocked:
            raise CommandError(
                "Blocked: nothing was changed." if not check else "Blocked: a real run would be refused.",
                returncode=2,
            )
        if check:
            if plan.has_drift:
                raise CommandError("Catalog drift detected (nothing was written).", returncode=1)
            self.stdout.write("Catalog is in sync.")
        else:
            self.stdout.write("Catalog synchronised." if plan.has_drift else "Catalog already in sync.")
