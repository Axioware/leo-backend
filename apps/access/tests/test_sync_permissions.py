"""sync_permissions: create, update, retire, reactivate, D2/D3 blocking, drift, idempotency."""

import pytest

from apps.access import registry
from apps.access.catalog_sync import choices_compatible
from apps.access.models import MembershipPermission, Permission
from apps.access.resolver import get_effective

from .sync_support import (
    capture, override, run, snapshot, statements_on, use_definitions, write_statements,
)

pytestmark = pytest.mark.django_db

DEFS = registry.all_definitions()


# --- create ---------------------------------------------------------------------


def test_empty_catalog_gets_every_registry_code_with_exact_fields():
    code, out, _ = run()
    assert code == 0 and f"{len(DEFS)} to create" in out
    rows = {p.code: p for p in Permission.objects.all()}
    assert set(rows) == {d.code for d in DEFS}
    for d in DEFS:
        p = rows[d.code]
        assert (p.module, p.action, p.name, p.description, p.kind) == (
            d.module, d.action, d.name, d.description, d.kind)
        assert (list(p.choices), p.admin_only, p.read_only_safe, p.is_active) == (
            list(d.choices), d.admin_only, d.read_only_safe, True)


def test_create_leaves_existing_rows_alone(catalog):
    before = snapshot()
    Permission.objects.filter(code="leads.view").delete()
    code, out, _ = run()
    assert code == 0 and "+ create      leads.view" in out and "1 to create" in out
    after = snapshot()
    assert {k: v for k, v in after.items() if k != "leads.view"} == {
        k: v for k, v in before.items() if k != "leads.view"}


# --- update ---------------------------------------------------------------------


def test_changed_registry_fields_are_updated_and_only_those_rows_written(catalog, monkeypatch):
    before = snapshot()
    use_definitions(monkeypatch, **{
        "leads.view": {"name": "Look at leads", "description": "new text"},
        "leads.delete": {"admin_only": True},
    })
    code, out, _ = run()
    assert code == 0
    assert "~ update      leads.view  (name, description)" in out
    assert "~ update      leads.delete  (admin_only)" in out
    after = snapshot()
    assert after["leads.view"][1:3] == ("Look at leads", "new text")
    assert after["leads.delete"][5] is True
    changed = {k for k in after if after[k] != before[k]}
    assert changed == {"leads.view", "leads.delete"}


def test_rows_drifted_in_the_database_are_restored(catalog):
    Permission.objects.filter(code="leads.create").update(name="Hacked", module="zzz", admin_only=True)
    code, out, _ = run()
    assert code == 0 and "leads.create  (module, name, admin_only)" in out
    p = Permission.objects.get(code="leads.create")
    assert (p.name, p.module, p.admin_only) == ("Create leads", "leads", False)


# --- retire ---------------------------------------------------------------------


def test_retire_keeps_the_row_its_overrides_and_audit_and_ignores_the_override(svc, monkeypatch):
    user = svc["user"]
    override(user, "leads.delete")
    assert get_effective(user).value("leads.delete") is True
    rows_before = Permission.objects.count()
    with monkeypatch.context() as m:
        use_definitions(m, drop={"leads.delete"})
        code, out, _ = run()
    assert code == 0 and "- retire      leads.delete  (1 override(s) remain, ignored)" in out
    p = Permission.objects.get(code="leads.delete")
    assert p.is_active is False
    assert Permission.objects.count() == rows_before  # nothing deleted
    assert MembershipPermission.objects.filter(permission=p).count() == 1  # override stays
    assert get_effective(user).value("leads.delete") is False  # ...and is ignored


def test_already_retired_rows_are_left_alone(svc, monkeypatch):
    use_definitions(monkeypatch, drop={"leads.delete"})
    run()
    before = snapshot()
    code, out, _ = run()
    assert code == 0 and "already retired" in out and "0 to retire" in out
    assert snapshot() == before


# --- reactivate (D2) ------------------------------------------------------------


@pytest.fixture
def retired_with_override(svc, monkeypatch):
    override(svc["user"], "leads.delete")
    with monkeypatch.context() as m:
        use_definitions(m, drop={"leads.delete"})
        run()
    return svc


def test_reactivation_with_dormant_overrides_is_blocked_without_the_flag(retired_with_override):
    before = snapshot()
    code, out, msg = run()
    assert code == 2 and "BLOCKED" in out and "--allow-reactivate" in out
    assert "nothing was changed" in msg.lower()
    assert snapshot() == before
    assert Permission.objects.get(code="leads.delete").is_active is False


def test_reactivation_with_the_flag_restores_the_dormant_override(retired_with_override):
    code, out, _ = run("--allow-reactivate")
    assert code == 0 and "^ reactivate  leads.delete  (1 dormant override(s))" in out
    assert Permission.objects.get(code="leads.delete").is_active is True
    assert get_effective(retired_with_override["user"]).value("leads.delete") is True


def test_reactivation_without_overrides_needs_no_flag(svc, monkeypatch):
    with monkeypatch.context() as m:
        use_definitions(m, drop={"leads.delete"})
        run()
    code, out, _ = run()
    assert code == 0 and "^ reactivate  leads.delete  (0 dormant" in out
    assert Permission.objects.get(code="leads.delete").is_active is True


# --- kind / choices (D3) --------------------------------------------------------

SCOPE = "leads.scope"


def scope_choices(*choices, admin, user="own", ro="all"):
    return {SCOPE: {"choices": tuple(choices), "admin": admin, "user": user, "read_only": ro}}


@pytest.mark.parametrize(
    "old,new,ok",
    [
        (("own", "all"), ("own", "all"), True),
        (("own", "all"), ("own", "all", "team"), True),  # appended at the end
        (("own", "all"), ("all", "own"), False),  # reordered
        (("own", "all"), ("team", "own", "all"), False),  # inserted before
        (("own", "all"), ("own", "team", "all"), False),  # inserted in the middle
        (("own", "all"), ("own", "everyone"), False),  # renamed
        (("own", "all"), ("own",), False),  # removed
    ],
)
def test_choices_compatible_is_strictly_append_only(old, new, ok):
    assert choices_compatible("choice", old, "choice", new) is ok


def test_kind_change_is_never_compatible():
    assert choices_compatible("boolean", [], "choice", ["a", "b"]) is False


def test_append_only_choice_change_is_applied_even_with_overrides(svc, monkeypatch):
    override(svc["user"], SCOPE, value="all")
    use_definitions(monkeypatch, **scope_choices("own", "all", "team", admin="team"))
    code, out, _ = run()
    assert code == 0 and "leads.scope  (choices)" in out
    assert Permission.objects.get(code=SCOPE).choices == ["own", "all", "team"]


@pytest.mark.parametrize(
    "new",
    [
        scope_choices("all", "own", admin="own", user="own", ro="all"),  # reordered
        scope_choices("own", "everyone", admin="everyone", ro="everyone"),  # renamed
    ],
)
def test_incompatible_choice_change_is_blocked_when_overrides_exist(svc, monkeypatch, new):
    override(svc["user"], SCOPE, value="all")
    before = snapshot()
    use_definitions(monkeypatch, **new)
    code, out, _ = run()
    assert code == 2 and "BLOCKED: kind/choices change" in out and "[1 override(s)]" in out
    assert snapshot() == before


def test_incompatible_choice_change_is_allowed_when_no_overrides_exist(svc, monkeypatch):
    use_definitions(monkeypatch, **scope_choices("all", "own", admin="own", user="own", ro="all"))
    code, _, _ = run()
    assert code == 0
    assert Permission.objects.get(code=SCOPE).choices == ["all", "own"]


def test_kind_change_blocked_with_overrides_allowed_without(svc, monkeypatch):
    change = {"leads.view": {"kind": "choice", "choices": ("no", "yes"),
                             "admin": "yes", "user": "yes", "read_only": "yes"}}
    use_definitions(monkeypatch, **change)
    assert run("--check")[0] == 1  # no overrides on leads.view: allowed
    override(svc["user"], "leads.view", effect="deny")
    code, out, _ = run()
    assert code == 2 and "BLOCKED" in out


def test_rule_flag_changes_apply_with_a_warning(svc, monkeypatch):
    override(svc["user"], "leads.delete")
    use_definitions(monkeypatch, **{"leads.delete": {"admin_only": True}})
    code, out, _ = run()
    assert code == 0 and "warning: admin_only changed; 1 existing override(s)" in out


# --- stale plans -----------------------------------------------------------------


def test_a_real_run_never_trusts_an_earlier_read(svc, monkeypatch):
    """check says 'reactivation is fine'; an override appears; the real run re-evaluates."""
    from apps.access import catalog_sync

    with monkeypatch.context() as m:
        use_definitions(m, drop={"leads.delete"})
        run()
    assert run("--check")[0] == 1  # would reactivate: nothing blocks it yet
    # A dormant override appears (as a service call that read "active" earlier could).
    # save_base() skips the model's own checks, standing in for an insert by a
    # service call that read the permission as active before it was retired.
    MembershipPermission(
        company=svc["user"].company, membership=svc["user"],
        permission=Permission.objects.get(code="leads.delete"), effect="grant",
    ).save_base(force_insert=True)
    code, out, _ = run()  # builds its own plan under the lock
    assert code == 2 and "BLOCKED" in out
    assert Permission.objects.get(code="leads.delete").is_active is False
    import inspect

    assert "plan" not in inspect.signature(catalog_sync.sync).parameters


def test_the_real_run_locks_and_check_does_not(svc, monkeypatch):
    from django.db.models import QuerySet

    calls = []
    real = QuerySet.select_for_update

    def spy(self, *a, **k):
        calls.append(k)
        return real(self, *a, **k)

    monkeypatch.setattr(QuerySet, "select_for_update", spy)
    run("--check")
    assert calls == []
    run()
    assert calls == [{}]  # plain FOR UPDATE, not "no key"


# --- query behavior -------------------------------------------------------------


def test_check_on_an_in_sync_catalog_is_one_catalog_read_and_nothing_else(catalog):
    with capture() as ctx:
        code, out, _ = run("--check")
    assert code == 0 and "in sync" in out
    assert len(statements_on(ctx, "access_permission")) == 1
    assert statements_on(ctx, "access_membershippermission") == []  # no count needed
    assert write_statements(ctx) == []


def test_real_create_is_one_bulk_insert():
    with capture() as ctx:
        run()
    inserts = [s for s in write_statements(ctx) if s.startswith("INSERT")]
    assert len(inserts) == 1
    assert Permission.objects.count() == len(DEFS)


def test_override_counts_are_one_aggregate_for_all_candidates(svc, monkeypatch):
    for code in ("leads.delete", "leads.create", "leads.edit"):
        override(svc["user"], code)
    use_definitions(monkeypatch, drop={"leads.delete", "leads.create", "leads.edit"})
    with capture() as ctx:
        code, out, _ = run()
    assert code == 0 and out.count("- retire") == 3
    assert len(statements_on(ctx, "access_membershippermission")) == 1
    assert "GROUP BY" in statements_on(ctx, "access_membershippermission")[0].upper()


def test_changed_row_updates_are_one_statement_per_row(catalog):
    Permission.objects.filter(code__in=["leads.view", "leads.edit"]).update(name="zz")
    with capture() as ctx:
        run()
    assert len([s for s in write_statements(ctx) if s.startswith("UPDATE")]) == 2


# --- drift detection (--check) --------------------------------------------------


def drift_create(svc, mp):
    Permission.objects.filter(code="leads.view").delete()


def drift_update(svc, mp):
    Permission.objects.filter(code="leads.view").update(name="zz")


def drift_retire(svc, mp):
    Permission.objects.create(code="legacy.thing", module="legacy", action="view", name="Legacy")


def drift_reactivate(svc, mp):
    Permission.objects.filter(code="leads.view").update(is_active=False)


@pytest.mark.parametrize("make", [drift_create, drift_update, drift_retire, drift_reactivate])
def test_check_reports_each_kind_of_drift_and_writes_nothing(svc, monkeypatch, make):
    make(svc, monkeypatch)
    before = snapshot()
    with capture() as ctx:
        code, out, msg = run("--check")
    assert code == 1 and "drift" in msg.lower()
    assert write_statements(ctx) == []
    assert snapshot() == before
    # the real run then applies exactly what check reported
    code2, out2, _ = run()
    assert code2 == 0
    assert out2.splitlines()[:-1] == out.splitlines()
    assert run("--check")[0] == 0


def test_check_reports_blocked_changes_as_exit_2(retired_with_override):
    before = snapshot()
    with capture() as ctx:
        code, out, msg = run("--check")
    assert code == 2 and "BLOCKED" in out and "refused" in msg
    assert write_statements(ctx) == [] and snapshot() == before


def test_check_exit_0_when_in_sync(catalog):
    code, out, _ = run("--check")
    assert code == 0 and "Catalog is in sync." in out


# --- idempotency ------------------------------------------------------------------


def test_second_run_writes_nothing_and_keeps_updated_at():
    run()
    first = snapshot()
    with capture() as ctx:
        code, out, _ = run()
    assert code == 0 and "already in sync" in out
    assert write_statements(ctx) == []
    assert snapshot() == first
    run(); run()
    assert snapshot() == first
