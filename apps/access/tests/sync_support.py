"""Helpers for the sync_permissions tests."""

import dataclasses
import re
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.access import registry
from apps.access.models import MembershipPermission, Permission


def run(*args):
    """Run the command. Returns (exit_code, stdout, error_message)."""
    out, err = StringIO(), StringIO()
    try:
        call_command("sync_permissions", *args, stdout=out, stderr=err)
        return 0, out.getvalue(), ""
    except CommandError as exc:
        return exc.returncode, out.getvalue(), str(exc)


def capture():
    return CaptureQueriesContext(connection)


def write_statements(ctx):
    return [
        q["sql"] for q in ctx.captured_queries
        if re.match(r"\s*(INSERT|UPDATE|DELETE)", q["sql"], re.I)
    ]


def statements_on(ctx, table):
    return [q["sql"] for q in ctx.captured_queries if table in q["sql"]]


def use_definitions(monkeypatch, *, drop=(), **changes):
    """
    Make the registry (as the command sees it) differ: drop codes and/or replace
    fields of some, e.g. use_definitions(mp, **{"leads.view": {"name": "X"}}).
    The dict form is needed because codes contain dots.
    """
    defs = []
    for d in registry.all_definitions():
        if d.code in drop:
            continue
        defs.append(dataclasses.replace(d, **changes[d.code]) if d.code in changes else d)
    monkeypatch.setattr(registry, "all_definitions", lambda: tuple(defs))
    return defs


def snapshot():
    return {
        p.code: (p.is_active, p.name, p.description, p.kind, tuple(p.choices),
                 p.admin_only, p.read_only_safe, p.module, p.action, p.updated_at)
        for p in Permission.objects.all()
    }


def override(membership, code, effect="grant", value=""):
    return MembershipPermission.objects.create(
        membership=membership, permission=Permission.objects.get(code=code),
        effect=effect, value=value,
    )
