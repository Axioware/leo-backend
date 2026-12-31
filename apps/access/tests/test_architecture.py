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

Which object is written (D2.2c-3 H3). Other models have a ``status`` field too (a Deal's,
cancelled by the Cancelled move). A write is therefore treated as a MEMBERSHIP write
unless its receiver is PROVEN, statically, to be another model; anything unproven stays
flagged (default deny). A receiver is proven to be model ``X`` when:
  * it is ``X`` itself or a chain rooted at it:  ``X.objects.filter(...).update(...)``,
    ``X(...)``, ``X.objects.get(...)``;
  * it is a local name every binding of which (in its function, enclosing functions, then
    the module) is such an expression, ``None``, a conditional of those, a parameter
    annotated ``X``, or a call to a module-level function of the same file whose return
    annotation is ``X`` or whose every ``return`` is such an expression;
where ``X`` is a class imported (``from ... import X``) or defined in the same module and
is NOT ``CompanyMembership`` or an alias of it (``import ... as``, ``Alias = CompanyMembership``).
Parameters without annotations, attributes (``self.membership``), loops, unpacking,
``apps.get_model(...)`` and names not imported are unproven, so still flagged.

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
MEMBERSHIP_MODEL = "CompanyMembership"
APPROVED_WRITERS = {"apps/access/services.py"}
SQL = re.compile(r"(?is)\b(update|insert\s+into)\b.*accounts_companymembership|accounts_companymembership.*\bset\b")
_DEPTH = 16  # resolution steps (one per expression node; a cycle runs out and is unproven)
# Manager / queryset methods that yield the same model (instances or a queryset of it). Any other
# attribute or method (``deal.membership``, ``deal.get_member()``) is unproven.
SAME_MODEL_METHODS = {
    "all", "filter", "exclude", "get", "first", "last", "latest", "earliest", "create",
    "select_for_update", "select_related", "prefetch_related", "order_by", "only", "defer",
    "using", "distinct", "annotate", "alias", "none", "reverse",
}


class _Module:
    """Static facts of one module used to decide which model a write's receiver is."""

    def __init__(self, tree):
        self.parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
        self.tree = tree
        self.classes = set()  # imported or defined class names (model candidates)
        self.membership = {MEMBERSHIP_MODEL}  # the membership model and its aliases
        self.functions = {}  # module-level functions by name
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    bound = alias.asname or alias.name
                    self.classes.add(bound)
                    if alias.name == MEMBERSHIP_MODEL:
                        self.membership.add(bound)
            elif isinstance(node, ast.ClassDef):
                self.classes.add(node.name)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node
        changed = True
        while changed:  # Alias = CompanyMembership (and chains of such aliases)
            changed = False
            for node in ast.walk(tree):
                if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                        and node.value.id in self.membership):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in self.membership:
                            self.membership.add(target.id)
                            changed = True

    # -- scopes and bindings -------------------------------------------------------------

    def scopes(self, node):
        """Enclosing function scopes, innermost first, then the module."""
        out, cur = [], self.parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                out.append(cur)
            cur = self.parents.get(cur)
        return [*out, self.tree]

    def _own_nodes(self, scope):
        """Nodes of ``scope`` not inside a nested function/class (their bindings are their own)."""
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            node = stack.pop()
            yield node
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                stack.extend(ast.iter_child_nodes(node))

    @staticmethod
    def _stores(target, name):
        """``target`` (re)binds ``name`` (a Name in Store context; ``x.attr = ...`` binds nothing)."""
        return any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store) for n in ast.walk(target))

    def bindings(self, scope, name):
        """Every binding of ``name`` in ``scope``: ("value", expr) / ("annotation", expr) / ("unknown", None)."""
        found = []
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = scope.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if arg is not None and arg.arg == name:
                    found.append(("annotation", arg.annotation) if arg.annotation is not None else ("unknown", None))
        for node in self._own_nodes(scope):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == name:
                        found.append(("value", node.value))
                    elif self._stores(target, name):
                        found.append(("unknown", None))  # unpacking (a, b = ...)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
                found.append(("annotation", node.annotation))
                if node.value is not None:
                    found.append(("value", node.value))
            elif isinstance(node, (ast.AugAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.target.id == name:
                found.append(("unknown", None))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                if self._stores(node.target, name):
                    found.append(("unknown", None))
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                if self._stores(node.optional_vars, name):
                    found.append(("unknown", None))
            elif isinstance(node, ast.ImportFrom):
                if any((alias.asname or alias.name) == name for alias in node.names):
                    found.append(("class", name))
            elif isinstance(node, ast.Import):
                if any((alias.asname or alias.name).split(".")[0] == name for alias in node.names):
                    found.append(("unknown", None))
            elif isinstance(node, ast.ClassDef) and node.name == name:
                found.append(("class", name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                found.append(("unknown", None))
            elif isinstance(node, ast.ExceptHandler) and node.name == name:
                found.append(("unknown", None))
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
                found.append(("unknown", None))
        return found

    # -- resolution ----------------------------------------------------------------------

    NONE = object()  # the constant None: neutral in a union of bindings

    def model_of(self, expr, at, depth=_DEPTH):
        """The model class name ``expr`` is proven to be (or yield), NONE for ``None``, else None (unproven)."""
        if depth <= 0 or expr is None:
            return None
        if isinstance(expr, ast.Constant) and expr.value is None:
            return self.NONE
        if isinstance(expr, ast.IfExp):
            return self._union([self.model_of(expr.body, at, depth - 1), self.model_of(expr.orelse, at, depth - 1)])
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):  # annotation X | None
            return self._union([self.model_of(expr.left, at, depth - 1), self.model_of(expr.right, at, depth - 1)])
        if isinstance(expr, ast.Subscript):  # annotation Optional[X]
            if ast.unparse(expr.value).rsplit(".", 1)[-1] == "Optional":
                return self._union([self.model_of(expr.slice, at, depth - 1), self.NONE])
            return self.model_of(expr.value, at, depth - 1)  # qs[0], X.objects.all()[:1]
        if isinstance(expr, ast.Attribute):
            if expr.attr == "objects":  # X.objects
                return self.model_of(expr.value, at, depth - 1)
            return None  # any other attribute: unproven
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name):
                cls = self._name(func.id, at, depth - 1)
                return cls if cls is not None else self._helper(func.id, at, depth - 1)  # X(...) or helper(...)
            if isinstance(func, ast.Attribute) and func.attr in SAME_MODEL_METHODS:
                return self.model_of(func.value, at, depth - 1)  # X.objects.filter(...).first()
            return None
        if isinstance(expr, ast.Name):
            return self._name(expr.id, at, depth - 1)
        return None

    def _name(self, name, at, depth):
        for scope in self.scopes(at):
            found = self.bindings(scope, name)
            if found:
                results = []
                for kind, value in found:
                    if kind == "unknown":
                        return None
                    if kind == "class":
                        results.append(MEMBERSHIP_MODEL if value in self.membership else value)
                    else:
                        results.append(self.model_of(value, value, depth))
                return self._union(results)
        return MEMBERSHIP_MODEL if name in self.membership else None

    def _helper(self, name, at, depth):
        fn = self.functions.get(name)
        if fn is None or depth <= 0:
            return None
        if fn.returns is not None:
            return self.model_of(fn.returns, fn.returns, depth)
        returns = [n for n in self._own_nodes(fn) if isinstance(n, ast.Return)]
        if not returns:
            return None
        return self._union([self.model_of(r.value, r.value, depth) if r.value is not None else self.NONE for r in returns])

    def _union(self, results):
        models = {r for r in results if r is not self.NONE}
        if None in models or len(models) != 1:
            return None
        return models.pop()

    def is_other_model(self, receiver, at):
        """True only when ``receiver`` is proven to be a model that is not the membership model."""
        model = self.model_of(receiver, at)
        return model is not None and model is not self.NONE and model not in self.membership


def scan_source(source, filename="<snippet>"):
    findings = []
    tree = ast.parse(source, filename)
    module = _Module(tree)

    def add(node, what):
        findings.append(f"{filename}:{node.lineno}: {what}")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                for sub in ast.walk(t):
                    if (isinstance(sub, ast.Attribute) and sub.attr in WATCHED
                            and not module.is_other_model(sub.value, sub)):
                        add(node, f"assigns .{sub.attr}")
        elif isinstance(node, ast.Call):
            func = ast.unparse(node.func)
            kwargs = {k.arg for k in node.keywords if k.arg}
            if func == "setattr" and len(node.args) >= 2:
                a = node.args[1]
                if (isinstance(a, ast.Constant) and a.value in WATCHED
                        and not module.is_other_model(node.args[0], node)):
                    add(node, f"setattr(..., {a.value!r})")
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None  # the queryset
            if func.endswith(".update") and kwargs & WATCHED and not module.is_other_model(receiver, node):
                add(node, f"update({', '.join(sorted(kwargs & WATCHED))}=...)")
            if func.endswith("bulk_update") and len(node.args) >= 2 and not module.is_other_model(receiver, node):
                fields = node.args[1]
                if isinstance(fields, (ast.List, ast.Tuple, ast.Set)):
                    names = {e.value for e in fields.elts if isinstance(e, ast.Constant)}
                    if names & WATCHED:
                        add(node, f"bulk_update fields {sorted(names & WATCHED)}")
            root = func.split(".", 1)[0].split("(", 1)[0]
            creates = root in module.membership and (
                func == root or func.rsplit(".", 1)[-1] in {"create", "get_or_create", "update_or_create"}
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


# --- receiver resolution (D2.2c-3 H3): membership writes stay flagged, proven other models do not ---

_MEMBERSHIP = "from apps.accounts.models import CompanyMembership\n"
_DEAL = "from apps.deals.models import Deal\n"


@pytest.mark.parametrize(
    "snippet",
    [
        # proven membership receivers
        _MEMBERSHIP + 'm = CompanyMembership.objects.get(pk=1)\nm.status = "removed"',
        _MEMBERSHIP + 'm = CompanyMembership.objects.get(pk=1)\nsetattr(m, "access_level", "admin")',
        _MEMBERSHIP + 'def f(m: CompanyMembership):\n    m.access_level = "admin"',
        _MEMBERSHIP + 'def _get(pk):\n    return CompanyMembership.objects.get(pk=pk)\n'
                      'def f():\n    m = _get(1)\n    m.status = "removed"',
        _MEMBERSHIP + 'CompanyMembership.objects.select_for_update().filter(pk=1).update(status="removed")',
        # aliases of the membership model never count as "another model"
        'from apps.accounts.models import CompanyMembership as CM\nCM.objects.filter(pk=1).update(status="removed")',
        'from apps.accounts.models import CompanyMembership as CM\nCM(company=c, user=u, status="active")',
        'from apps.accounts.models import CompanyMembership as CM\nCM.objects.create(company=c, user=u, access_level="admin")',
        _MEMBERSHIP + 'Membership = CompanyMembership\nMembership.objects.filter(pk=1).update(access_level="admin")',
        _MEMBERSHIP + 'M = CompanyMembership\nN = M\nN.objects.bulk_update(objs, ["status"])',
        # unproven receivers stay flagged (default deny), even next to a Deal
        'Deal.objects.filter(pk=1).update(status="cancelled")',  # Deal not imported: unproven
        _DEAL + 'def f(x):\n    d = Deal.objects.get(pk=1)\n    if x:\n        d = x\n    d.status = "cancelled"',
        _DEAL + 'd = Deal.objects.get(pk=1)\nd.opened_by.status = "removed"',  # an attribute of a Deal
        _DEAL + 'd = Deal.objects.get(pk=1)\nd.get_member().access_level = "admin"',  # not a same-model method
        _DEAL + 'def f(rows):\n    for d in rows:\n        d.status = "cancelled"',
        _DEAL + 'def f(d: "Deal"):\n    d.status = "cancelled"',  # string annotation: unproven
        _DEAL + 'd, e = Deal.objects.get(pk=1), x\nd.status = "cancelled"',
        # a proven Deal binding does not cover another, unproven rebinding of the same name
        _DEAL + 'def f(rows):\n    d = Deal.objects.get(pk=1)\n    for d in rows:\n        d.status = "removed"',
        _DEAL + 'def f(pair):\n    d = Deal.objects.get(pk=1)\n    d, e = pair\n    d.status = "removed"',
        _DEAL + 'def f():\n    d = lookup(1)\n    d.status = "cancelled"',  # unknown helper
        _DEAL + 'def _get():\n    return x\ndef f():\n    d = _get()\n    d.status = "cancelled"',
        _DEAL + 'def _get():\n    if y:\n        return Deal.objects.get(pk=1)\n    return z\n'
                'def f():\n    _get().status = "cancelled"',
        _DEAL + 'Model = apps.get_model("accounts", "CompanyMembership")\nModel.objects.filter(pk=1).update(status="x")',
        _DEAL + 'Deal = something_else()\nDeal.objects.filter(pk=1).update(status="removed")',  # rebound name
        _DEAL + 'def f(self):\n    self.membership.status = "removed"',
        _DEAL + 'def f(qs):\n    qs.update(status="removed")',
    ],
)
def test_membership_and_unproven_writes_stay_flagged(snippet):
    assert scan_source(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        _DEAL + 'd = Deal.objects.get(pk=1)\nd.status = "cancelled"',
        _DEAL + 'd = Deal.objects.select_for_update().filter(pk=1).first()\nd.status = "cancelled"',
        _DEAL + 'Deal.objects.filter(pk=1).update(status="cancelled")',
        _DEAL + 'Deal.objects.bulk_update(deals, ["status", "cancelled_at"])',
        _DEAL + 'd = Deal(status="open")\nsetattr(d, "status", "cancelled")',
        _DEAL + 'def f(d: Deal | None):\n    d.status = "cancelled"',
        _DEAL + 'def _open(lead) -> Deal:\n    return find(lead)\ndef f(lead):\n    _open(lead).status = "cancelled"',
        # the H3 shape: a helper returning a Deal queryset row, chosen conditionally, None otherwise
        _DEAL + 'def _open_deal(lead):\n    return Deal.objects.filter(lead=lead, status="open").first()\n'
                'def move(lead, gate):\n    open_deal = _open_deal(lead) if gate else None\n'
                '    if open_deal is not None:\n'
                '        open_deal.status, open_deal.cancelled_at = "cancelled", now()\n'
                '        def inner():\n            open_deal.status = "cancelled"\n        inner()',
    ],
)
def test_proven_non_membership_writes_are_allowed(snippet):
    assert scan_source(snippet) == [], snippet


def test_the_h3_deal_cancellation_is_recognised_as_a_deal_write():
    """``apps/leads/editing.py`` cancels a Deal (``open_deal.status = ...``) and scans clean; with its
    receiver made unproven (an unknown helper) the same line is flagged: the pass is proof, not a gap."""
    path = APPS_DIR / "leads" / "editing.py"
    source = path.read_text()
    assert "open_deal.status" in source and scan_source(source, "editing.py") == []
    unproven = source.replace("open_deal = _open_deal(lead) if", "open_deal = lookup(lead) if")
    assert unproven != source
    assert any("assigns .status" in f for f in scan_source(unproven, "editing.py"))
