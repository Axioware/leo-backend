import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.access.models import (
    AccessChangeLog,
    AppendOnlyViolation,
    MembershipPermission,
    Permission,
)

pytestmark = pytest.mark.django_db


def mk(world, member, code, effect="grant", value="", **kw):
    return MembershipPermission(
        membership=member, permission=world["catalog"][code], effect=effect, value=value, **kw
    )


def err_code(exc):
    return exc.value.code


# --- MembershipPermission rules -------------------------------------------

def test_company_is_taken_from_the_membership(world):
    row = mk(world, world["user"], "leads.delete", company=world["c2"])
    row.save()
    assert row.company_id == world["c1"].pk


@pytest.mark.parametrize(
    "code,effect,value",
    [("leads.delete", "grant", "x"), ("leads.scope", "grant", "bogus"),
     ("leads.scope", "grant", ""), ("leads.delete", "deny", "x")],
)
def test_invalid_override_values_rejected(world, code, effect, value):
    with pytest.raises(ValidationError) as e:
        mk(world, world["user"], code, effect, value).save()
    assert err_code(e) == "invalid_override_value"


def test_cross_company_granted_by_rejected(world):
    with pytest.raises(ValidationError) as e:
        mk(world, world["user"], "leads.delete", granted_by=world["other"]).save()
    assert err_code(e) == "cross_company_granted_by"


def test_retired_permission_blocks_new_rows_but_not_existing_ones(world):
    row = mk(world, world["user"], "leads.delete")
    row.save()
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    row.refresh_from_db()
    row.effect = "deny"
    row.save()  # existing row keeps working
    with pytest.raises(ValidationError) as e:
        mk(world, world["ro"], "leads.delete").save()
    assert err_code(e) == "permission_retired"


def test_existing_override_cannot_be_repointed(world):
    row = mk(world, world["user"], "leads.delete")
    row.save()
    row.membership = world["ro"]
    with pytest.raises(ValidationError) as e:
        row.save()
    assert err_code(e) == "override_immutable"
    row.refresh_from_db()
    row.permission = world["catalog"]["leads.create"]
    with pytest.raises(ValidationError):
        row.save()
    with pytest.raises(ValidationError):
        MembershipPermission.objects.all().update(membership=world["ro"])
    with pytest.raises(ValidationError):
        MembershipPermission.objects.bulk_update([row], ["permission"])


def test_effect_and_value_of_an_existing_override_may_change(world):
    row = mk(world, world["user"], "leads.scope", value="all")
    row.save()
    row.effect, row.value = "deny", ""
    row.save()
    assert MembershipPermission.objects.get().effect == "deny"


def test_bulk_create_runs_the_same_rules(world):
    with pytest.raises(ValidationError):
        MembershipPermission.objects.bulk_create([mk(world, world["user"], "leads.scope", value="zzz")])
    assert MembershipPermission.objects.count() == 0


def test_duplicate_override_hits_the_unique_constraint(world):
    mk(world, world["user"], "leads.delete").save()
    with pytest.raises(IntegrityError), transaction.atomic():
        mk(world, world["user"], "leads.delete", "deny").save()


def test_database_check_rejects_deny_with_value_even_when_app_rules_are_bypassed(world):
    row = mk(world, world["user"], "leads.scope", "deny", "all")
    row.company_id = world["c1"].pk
    with pytest.raises(IntegrityError), transaction.atomic():
        MembershipPermission._base_manager.bulk_create([row])


def test_full_clean_reports_rule_violations(world):
    with pytest.raises(ValidationError):
        mk(world, world["user"], "leads.delete", value="x").full_clean(exclude=["company"])


# --- AccessChangeLog ------------------------------------------------------

def log(world, **kw):
    data = dict(
        company=world["c1"], actor=world["admin"], source="api", target=world["user"],
        kind="access_level", old_value="user", new_value="admin",
    )
    data.update(kw)
    return AccessChangeLog.objects.create(**data)


def test_log_row_can_be_created_and_company_follows_the_target(world):
    entry = log(world, company=None) if False else AccessChangeLog(
        actor=world["admin"], source="api", target=world["user"], kind="status",
        old_value="active", new_value="removed",
    )
    entry.save()
    assert entry.company_id == world["c1"].pk


def test_log_is_append_only_in_the_orm(world):
    entry = log(world)
    entry.new_value = "tampered"
    with pytest.raises(AppendOnlyViolation):
        entry.save()
    with pytest.raises(AppendOnlyViolation):
        entry.delete()
    with pytest.raises(AppendOnlyViolation):
        AccessChangeLog.objects.all().update(new_value="x")
    with pytest.raises(AppendOnlyViolation):
        AccessChangeLog.objects.all().delete()
    with pytest.raises(AppendOnlyViolation):
        AccessChangeLog.objects.bulk_update([entry], ["new_value"])
    assert AccessChangeLog.objects.get().new_value == "admin"


def test_log_rejects_cross_company_actor_or_target(world):
    with pytest.raises(ValidationError):
        log(world, actor=world["other"])
    with pytest.raises(ValidationError):
        log(world, target=world["other"])


def test_log_database_checks(world):
    with pytest.raises(IntegrityError), transaction.atomic():
        log(world, kind="grant")  # permission change must name the permission
    with pytest.raises(IntegrityError), transaction.atomic():
        log(world, permission=world["catalog"]["leads.delete"])  # access change must not
    log(world, kind="grant", permission=world["catalog"]["leads.delete"], new_value="grant")
    with pytest.raises(IntegrityError), transaction.atomic():
        log(world, kind="bogus")


def test_log_identity_combinations_are_enforced_by_the_database(world):
    from apps.accounts.models import User

    operator = User.objects.create_user(email="op@example.com", password="pw-12345!x")
    ok = [
        dict(source="api", actor=world["admin"], operator=None),
        dict(source="django_admin", actor=world["admin"], operator=None),
        dict(source="django_admin", actor=None, operator=operator),
        dict(source="system", actor=None, operator=None),
    ]
    bad = [
        dict(source="api", actor=None, operator=None),
        dict(source="api", actor=None, operator=operator),
        dict(source="api", actor=world["admin"], operator=operator),
        dict(source="django_admin", actor=None, operator=None),
        dict(source="django_admin", actor=world["admin"], operator=operator),  # never both
        dict(source="system", actor=world["admin"], operator=None),
        dict(source="system", actor=None, operator=operator),
    ]
    for combo in ok:
        log(world, **combo)
    for combo in bad:
        with pytest.raises(IntegrityError), transaction.atomic():
            log(world, **combo)
