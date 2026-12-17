"""
Architecture test: nothing outside the access services may write a
CompanyMembership's ``access_level`` or ``status``.

Detected in application code (tests and migrations excluded), with the approved
writer modules allow-listed:
  * attribute assignment:        member.status = ..., member.access_level += ...
  * setattr(x, "status", ...)
  * queryset updates:            .update(status=...), .update(access_level=...)
  * bulk_update(..., ["status"])
  * creation with those kwargs:  CompanyMembership(...), CompanyMembership.objects.create(...)
  * raw SQL strings that UPDATE/INSERT INTO accounts_companymembership

Known limits (it is a tripwire, not a proof): dynamic ``update(**kwargs)``,
``defaults={...}`` dicts and SQL assembled at runtime are not seen.
"""

import ast
import re
from pathlib import Path

import pytest

APPS_DIR = Path(__file__).resolve().parents[2]  # .../apps
ROOT = APPS_DIR.parent
WATCHED = {"access_level", "status"}
APPROVED_WRITERS = {"apps/access/services.py"}
SQL = re.compile(r"(?is)\b(update|insert\s+into)\b.*accounts_companymembership|accounts_companymembership.*\bset\b")


def scan_source(source, filename="<snippet>"):
    findings = []
    tree = ast.parse(source, filename)

    def add(node, what):
        findings.append(f"{filename}:{node.lineno}: {what}")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                for sub in ast.walk(t):
                    if isinstance(sub, ast.Attribute) and sub.attr in WATCHED:
                        add(node, f"assigns .{sub.attr}")
        elif isinstance(node, ast.Call):
            func = ast.unparse(node.func)
            kwargs = {k.arg for k in node.keywords if k.arg}
            if func == "setattr" and len(node.args) >= 2:
                a = node.args[1]
                if isinstance(a, ast.Constant) and a.value in WATCHED:
                    add(node, f"setattr(..., {a.value!r})")
            if func.endswith(".update") and kwargs & WATCHED:
                add(node, f"update({', '.join(sorted(kwargs & WATCHED))}=...)")
            if func.endswith("bulk_update") and len(node.args) >= 2:
                fields = node.args[1]
                if isinstance(fields, (ast.List, ast.Tuple, ast.Set)):
                    names = {e.value for e in fields.elts if isinstance(e, ast.Constant)}
                    if names & WATCHED:
                        add(node, f"bulk_update fields {sorted(names & WATCHED)}")
            creates = func == "CompanyMembership" or (
                "CompanyMembership" in func
                and func.rsplit(".", 1)[-1] in {"create", "get_or_create", "update_or_create"}
            )
            if creates and kwargs & WATCHED:  # reads such as .filter(status=...) are fine
                add(node, f"{func}({', '.join(sorted(kwargs & WATCHED))}=...)")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if SQL.search(node.value):
                add(node, "raw SQL against accounts_companymembership")
    return findings


def application_files():
    for path in sorted(APPS_DIR.rglob("*.py")):
        parts = set(path.relative_to(APPS_DIR).parts)
        if parts & {"tests", "migrations", "__pycache__"} or path.name.startswith("test_"):
            continue
        yield path


def scan_application(allow=APPROVED_WRITERS):
    out = []
    for path in application_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in allow:
            continue
        out += scan_source(path.read_text(), rel)
    return out


def test_no_direct_writes_to_access_level_or_status_outside_the_services():
    assert scan_application() == []


def test_the_scanner_really_sees_the_services_writes():
    """Without the allow-list the services file must be flagged: the detector is not vacuous."""
    findings = scan_application(allow=set())
    assert any("apps/access/services.py" in f and "assigns .access_level" in f for f in findings)
    assert any("apps/access/services.py" in f and "assigns .status" in f for f in findings)


@pytest.mark.parametrize(
    "snippet",
    [
        'm.status = "removed"',
        'self.membership.access_level = "admin"',
        'm.status += "x"',
        'setattr(m, "access_level", "admin")',
        'CompanyMembership.objects.filter(pk=1).update(status="active")',
        'qs.update(access_level="admin")',
        'CompanyMembership.objects.bulk_update(objs, ["status", "updated_at"])',
        'CompanyMembership.objects.create(company=c, user=u, access_level="admin")',
        'CompanyMembership(company=c, user=u, status="active")',
        'cursor.execute("UPDATE accounts_companymembership SET status = %s", [1])',
        'cursor.execute("insert into accounts_companymembership (id) values (1)")',
    ],
)
def test_scanner_flags_direct_writes(snippet):
    assert scan_source(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'class M:\n    status = models.CharField(max_length=20)\n    access_level = models.CharField(max_length=20)',
        'company.name = "x"',
        'qs.update(updated_at=now)',
        'CompanyMembership.objects.create(company=c, user=u)',
        'obj.save(update_fields=["updated_at"])',
        'x = membership.status',
        'CompanyMembership.objects.filter(status="active", access_level="admin")',
        'CompanyMembership.objects.select_related("company").filter(status=1).exclude(pk=2)',
        'CompanyMembership.objects.get(user=u, status="active")',
        'cursor.execute("SELECT * FROM accounts_companymembership")',
        'JobRole.objects.create(company=c, name="x", status_note="y")',
    ],
)
def test_scanner_ignores_reads_and_field_declarations(snippet):
    assert scan_source(snippet) == [], snippet
