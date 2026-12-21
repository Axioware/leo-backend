"""
Architecture test: ``password`` and ``credentials_version`` are written only through
``accounts.User.save`` (which bumps the version on every real password change and never lets a
stale instance write either column) and ``apps.authn.sessions`` (sign out everywhere).
QuerySet.update(), bulk_update() and raw SQL would bypass the model, so they are flagged
anywhere else in application code (tests and migrations excluded).

Detected: .update(password=/credentials_version=), bulk_update(..., [those]), assigning
``.credentials_version``, and raw SQL that UPDATEs accounts_user. Assigning ``.password`` is
NOT flagged: a save() after it is a detected password change. A tripwire, not a proof.
"""

import ast
import re

import pytest

from apps.access.tests.test_architecture import ROOT, application_files

WATCHED = {"password", "credentials_version"}
APPROVED = {"apps/accounts/models.py", "apps/authn/sessions.py"}
SQL = re.compile(r"(?is)\bupdate\s+\"?accounts_user\"?\s+set\b")


def scan_source(source, filename="<snippet>"):
    found = []
    for node in ast.walk(ast.parse(source, filename)):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Attribute) and sub.attr == "credentials_version":
                        found.append(f"{filename}:{node.lineno}: assigns .credentials_version")
        elif isinstance(node, ast.Call):
            func = ast.unparse(node.func)
            kwargs = {k.arg for k in node.keywords if k.arg}
            if func.endswith(".update") and kwargs & WATCHED:
                found.append(f"{filename}:{node.lineno}: update({', '.join(sorted(kwargs & WATCHED))}=...)")
            if func.endswith("bulk_update") and len(node.args) >= 2 and isinstance(node.args[1], (ast.List, ast.Tuple, ast.Set)):
                names = {e.value for e in node.args[1].elts if isinstance(e, ast.Constant)}
                if names & WATCHED:
                    found.append(f"{filename}:{node.lineno}: bulk_update {sorted(names & WATCHED)}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and SQL.search(node.value):
            found.append(f"{filename}:{node.lineno}: raw SQL UPDATE accounts_user")
    return found


def scan_application(allow=APPROVED):
    out = []
    for path in application_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel not in allow:
            out += scan_source(path.read_text(), rel)
    return out


def test_password_and_credentials_version_are_written_only_by_the_model_and_sessions():
    assert scan_application() == []


def test_the_scanner_really_sees_the_approved_writers():
    findings = scan_application(allow=set())
    assert any(f.startswith("apps/accounts/models.py") and "update(password=...)" in f for f in findings)
    assert any(f.startswith("apps/authn/sessions.py") and "update(credentials_version=...)" in f for f in findings)


@pytest.mark.parametrize("snippet", [
    'User.objects.filter(pk=1).update(password="x")',
    'qs.update(credentials_version=F("credentials_version") + 1)',
    'User.objects.bulk_update(users, ["password"])',
    'user.credentials_version = 0',
    'user.credentials_version += 1',
    'cursor.execute("UPDATE accounts_user SET password = %s", [h])',
])
def test_scanner_flags_bypasses(snippet):
    assert scan_source(snippet), snippet


@pytest.mark.parametrize("snippet", [
    'user.password = make_password(raw)',
    'user.set_password(raw)',
    'User.objects.filter(pk=1).update(email_verified_at=now)',
    'x = user.credentials_version',
    'User.objects.filter(credentials_version=1)',
    'cursor.execute("SELECT password FROM accounts_user")',
    'class User:\n    credentials_version = models.PositiveIntegerField(default=0)',
])
def test_scanner_ignores_reads_and_sanctioned_paths(snippet):
    assert scan_source(snippet) == [], snippet
