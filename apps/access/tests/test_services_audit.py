import inspect

import pytest
from django.db import transaction

from apps.access import actors, services
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec as O,
    change_access_level,
    set_membership_status,
    set_permission_override,
    set_permission_overrides,
)
from apps.accounts.models import CompanyMembership

pytestmark = pytest.mark.django_db


def api(m):
    return actors.Actor.api(m)


def test_no_service_accepts_a_company_argument():
    """The company always comes from the locked target row, never from the caller."""
    for fn in (
        change_access_level, set_membership_status, set_permission_overrides,
        set_permission_override, services.clear_permission_override,
    ):
        names = set(inspect.signature(fn).parameters)
        assert not names & {"company", "company_id"}, fn.__name__


def test_log_company_is_the_targets_company(svc):
    change_access_level(api(svc["admin"]), svc["user"], "read_only")
    assert AccessChangeLog.objects.get().company_id == svc["c1"].pk


def test_every_changed_code_gets_exactly_one_entry_with_old_and_new_values(svc):
    set_permission_overrides(api(svc["admin"]), svc["user"],
                             [O("leads.delete", "grant"), O("leads.scope", "grant", "all")])
    AccessChangeLog.objects.all()  # entries so far
    result = set_permission_overrides(
        api(svc["admin"]), svc["user"],
        [O("leads.delete", "deny"), O("leads.scope", "grant", "all"), O("leads.create", "deny")],
    )
    got = {(e.permission.code, e.kind, e.old_value, e.new_value) for e in result.log_entries}
    assert got == {
        ("leads.delete", "deny", "grant", "deny"),
        ("leads.create", "deny", "", "deny"),
    }  # leads.scope was unchanged: no entry


def test_changes_roll_back_together_with_an_enclosing_transaction(svc):
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            change_access_level(api(svc["admin"]), svc["user"], "read_only")
            set_permission_override(api(svc["admin"]), svc["user"], O("leads.view", "deny"))
            raise RuntimeError("caller fails after the services succeeded")
    assert CompanyMembership.objects.get(pk=svc["user"].pk).access_level == "user"
    assert MembershipPermission.objects.filter(membership=svc["user"]).count() == 0
    assert AccessChangeLog.objects.count() == 0


def test_rejected_calls_write_nothing(svc):
    from apps.access.exceptions import AccessDenied

    with pytest.raises(AccessDenied):
        change_access_level(api(svc["user"]), svc["ro"], "user")
    with pytest.raises(AccessDenied):
        set_permission_override(api(svc["manager"]), svc["admin2"], O("leads.delete", "deny"))
    assert AccessChangeLog.objects.count() == 0
