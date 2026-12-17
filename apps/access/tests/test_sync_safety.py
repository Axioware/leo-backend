"""sync_permissions safety: never deletes, atomic, read-only check, invalid input, no automatic hooks."""

import ast
import dataclasses
from pathlib import Path

import pytest
from django.db import connection
from django.db.models.signals import post_migrate

from apps.access import registry
from apps.access.models import AccessChangeLog, MembershipPermission, Permission

from .admin_support import post_change
from .sync_support import capture, override, run, snapshot, statements_on, use_definitions, write_statements

pytestmark = pytest.mark.django_db

APPS = Path(__file__).resolve().parents[2]
ROOT = APPS.parent
ALLOWED = {
    "apps/access/catalog_sync.py",
    "apps/access/management/commands/sync_permissions.py",
}


# --- historical records are never deleted ---------------------------------------


def test_retiring_everything_deletes_nothing_and_touches_no_history(svc, op_client, monkeypatch):
    override(svc["user"], "leads.delete")
    post_change(op_client, svc["user"], access_level="read_only")  # one AccessChangeLog row
    perms, mps, logs = Permission.objects.count(), MembershipPermission.objects.count(), AccessChangeLog.objects.count()
    monkeypatch.setattr(registry, "all_definitions", lambda: ())
    code, out, _ = run()
    assert code == 0 and out.count("- retire") == perms
    assert Permission.objects.count() == perms
    assert not Permission.objects.filter(is_active=True).exists()
    assert MembershipPermission.objects.count() == mps
    assert AccessChangeLog.objects.count() == logs


def test_sync_modules_contain_no_delete_or_raw_sql():
    for rel in ALLOWED:
        tree = ast.parse((ROOT / rel).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"delete", "execute", "executemany", "raw", "cursor"}, (rel, node.lineno, node.attr)


# --- one atomic unit ---------------------------------------------------------------


def test_a_failure_midway_rolls_back_the_whole_run(catalog, monkeypatch):
    Permission.objects.filter(code__in=["leads.view", "leads.edit", "leads.create"]).update(name="zz")
    Permission.objects.filter(code="leads.delete").delete()  # also a pending create
    before = snapshot()
    real_save, calls = Permission.save, []

    def flaky(self, *a, **k):
        calls.append(self.code)
        if len(calls) == 2:
            raise RuntimeError("disk on fire")
        return real_save(self, *a, **k)

    monkeypatch.setattr(Permission, "save", flaky)
    with pytest.raises(RuntimeError):
        run()
    monkeypatch.undo()
    assert snapshot() == before  # the bulk create and the first update are gone too
    assert not Permission.objects.filter(code="leads.delete").exists()


# --- invalid or duplicate definitions -------------------------------------------------


def broken(**kw):
    base = registry.get_definition("leads.view")
    return dataclasses.replace(base, **kw)


BAD = {
    "duplicate": lambda: [registry.get_definition("leads.view")] * 2,
    "bad_code": lambda: [broken(code="Leads View")],
    "code_module_mismatch": lambda: [broken(code="other.view")],
    "boolean_with_choices": lambda: [broken(choices=("a", "b"))],
    "choice_with_one": lambda: [dataclasses.replace(registry.get_definition("leads.scope"), choices=("own",))],
    "wrong_admin_baseline": lambda: [broken(admin=False)],
    "unknown_action": lambda: [broken(action="fly")],
    "code_too_long": lambda: [broken(code="leads." + "x" * 100)],
    "module_too_long": lambda: [broken(code="m" * 60 + ".view", module="m" * 60)],
    "name_too_long": lambda: [broken(name="n" * 200)],
}


@pytest.mark.parametrize("kind", list(BAD))
@pytest.mark.parametrize("mode", [[], ["--check"]])
def test_invalid_definitions_are_refused_before_any_write(catalog, monkeypatch, kind, mode):
    before = snapshot()
    defs = BAD[kind]()
    monkeypatch.setattr(registry, "all_definitions", lambda: tuple(defs))
    with capture() as ctx:
        code, out, msg = run(*mode)
    assert code == 2 and "Invalid permission definitions" in msg
    assert write_statements(ctx) == []
    assert out == ""  # no half report
    assert snapshot() == before


def test_all_problems_are_listed_together(catalog, monkeypatch):
    defs = [broken(name="n" * 200), broken(code="leads." + "x" * 100)]
    monkeypatch.setattr(registry, "all_definitions", lambda: tuple(defs))
    _, _, msg = run()
    assert "name is longer than 150" in msg and "code is longer than 100" in msg


def test_the_real_registry_is_still_validated_at_import():
    registry._validate_registry()
    bad = (*registry.all_definitions(), registry.all_definitions()[0])
    with pytest.raises(registry.ImproperlyConfigured):
        registry.validate_definitions(bad)


# --- tables not migrated ---------------------------------------------------------------


def test_missing_tables_give_a_clear_error_and_no_other_access(monkeypatch):
    monkeypatch.setattr(type(connection.introspection), "table_names", lambda self, *a, **k: [])
    with capture() as ctx:
        code, _, msg = run()
        code_check, _, _ = run("--check")
    assert code == code_check == 2 and "migrations" in msg
    assert statements_on(ctx, "access_permission") == []


# --- no automatic synchronisation ----------------------------------------------------------


def references_the_sync(tree):
    """Imports of catalog_sync, or calls passing 'sync_permissions'/'catalog_sync' as a string."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (
            "catalog_sync" in (node.module or "") or any(a.name == "catalog_sync" for a in node.names)
        ):
            return True
        if isinstance(node, ast.Import) and any("catalog_sync" in a.name for a in node.names):
            return True
        if isinstance(node, ast.Call):
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and (
                    arg.value == "sync_permissions" or "catalog_sync" in arg.value
                ):
                    return True
    return False


def test_the_detector_sees_imports_and_command_calls():
    assert references_the_sync(ast.parse("from apps.access import catalog_sync"))
    assert references_the_sync(ast.parse("from apps.access.catalog_sync import sync"))
    assert references_the_sync(ast.parse("call_command('sync_permissions')"))
    assert not references_the_sync(ast.parse("raise X('run sync_permissions first')"))


def test_nothing_but_the_command_references_the_sync():
    offenders = []
    for base in (APPS, ROOT / "config"):
        for path in base.rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or rel in ALLOWED or "__pycache__" in rel:
                continue
            if references_the_sync(ast.parse(path.read_text())):
                offenders.append(rel)
    assert offenders == []


def test_no_migration_signal_or_app_hook_runs_the_sync():
    from apps.access.apps import AccessConfig

    assert "ready" not in vars(AccessConfig)  # no start-up hook at all
    for receiver in post_migrate.receivers:
        fn = receiver[1]()
        module = getattr(fn, "__module__", "") or ""
        assert "catalog_sync" not in module and "sync_permissions" not in module
    for migration in (APPS / "access" / "migrations").glob("*.py"):
        assert not references_the_sync(ast.parse(migration.read_text()))
