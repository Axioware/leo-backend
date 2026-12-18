"""
Stage 8.1 review follow-up: the approval precondition (expected sequence), final-state
replay of codes the registry lacks, and a recorded starting access level.
"""

import pytest

from apps.access import catalog_sync, registry, services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import (
    approve_pending_access,
    change_access_level,
    clear_permission_override,
    pending_access_version,
    review_pending_access,
    record_membership_created,
    set_membership_status,
    set_permission_override,
)
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import CompanyMembership

from .test_pending_grants import (  # noqa: F401  (team is a fixture)
    BLOCKED, SYSTEM, UNVERIFIABLE, activate, api, deny, deactivate_account, fresh, give_manager,
    grant, holds, legacy_grant, lost, manager_grant, old_rules, refused, state, stored, team,
)

pytestmark = pytest.mark.django_db

STALE = "stale_approval"


def approve(team, who="admin", version=None):
    target = team["pending"]
    return approve_pending_access(
        api(team, who), target, pending_access_version(target) if version is None else version
    )


def unregistered(monkeypatch, code):
    real = registry.get_definition

    def get_definition(c):
        if c == code:
            raise registry.UnknownPermission(c)
        return real(c)

    monkeypatch.setattr(registry, "get_definition", get_definition)


# --- fix 1: the approval is of the history that was reviewed ------------------


def test_the_version_is_the_latest_sequence(team):
    assert pending_access_version(team["pending"]) == 0
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    assert pending_access_version(team["pending"]) == 1
    assert pending_access_version(team["pending"].pk) == 1  # an id works too
    assert pending_access_version(team["user"]) == 0  # per member


def test_an_approval_with_the_matching_version_succeeds(team):
    manager_grant(team)
    version = pending_access_version(team["pending"])
    result = approve_pending_access(api(team, "admin"), team["pending"], version)
    assert result.changed and [e.sequence for e in result.log_entries] == [version + 1, version + 2]
    assert pending_access_version(team["pending"]) == version + 2


def test_an_approval_of_an_empty_history_is_version_zero(team):
    assert approve_pending_access(api(team, "admin"), team["pending"], 0).changed


def test_a_change_after_the_review_makes_the_approval_stale(team):
    reviewed = pending_access_version(team["pending"])
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    before = state(team["pending"])
    assert refused(lambda: approve(team, version=reviewed)) == STALE
    assert state(team["pending"]) == before  # nothing written, not even an approval row
    assert not AccessChangeLog.objects.filter(kind="approved").exists()


def test_an_access_level_change_after_the_review_makes_the_approval_stale(team):
    reviewed = pending_access_version(team["pending"])
    change_access_level(api(team, "admin"), team["pending"], "read_only")
    assert refused(lambda: approve(team, version=reviewed)) == STALE


def test_another_approval_makes_the_approval_stale(team):
    manager_grant(team)
    reviewed = pending_access_version(team["pending"])
    approve(team, "admin")
    assert refused(lambda: approve(team, "admin2", version=reviewed)) == STALE
    assert AccessChangeLog.objects.filter(kind="approved").count() == 2  # only the first one


def test_a_status_change_after_the_review_makes_the_approval_stale(team):
    reviewed = pending_access_version(team["pending"])
    set_membership_status(SYSTEM, team["pending"], "removed")
    assert refused(lambda: approve(team, version=reviewed)) == STALE


def test_a_stale_approval_cannot_authorize_an_unseen_change(team, monkeypatch):
    """The Admin reviewed clean history; an unauthorized grant slips in; the approval is refused."""
    reviewed = pending_access_version(team["pending"])
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    assert refused(lambda: approve(team, version=reviewed)) == STALE
    assert refused(lambda: activate(team)) == BLOCKED  # and it still cannot activate
    assert approve(team).changed  # a fresh review, with the grant in view, can approve it
    assert activate(team).changed


@pytest.mark.parametrize("bad", [None, "3", 1.0, True])
def test_the_expected_sequence_must_be_an_int(team, bad):
    with pytest.raises(TypeError):
        approve_pending_access(api(team, "admin"), team["pending"], bad)


def test_the_precondition_keeps_the_other_approval_rules(team):
    version = pending_access_version(team["pending"])
    assert refused(lambda: approve_pending_access(api(team, "manager"), team["pending"], version),
                   AccessDenied) == "not_authorized"
    assert refused(lambda: approve_pending_access(api(team, "admin"), team["user"], 0)) == "not_pending"


# --- fix 3: only what is still stored needs someone to answer for it ------------


def test_a_grant_for_a_code_the_registry_lacks_then_cleared_needs_nobody(team, monkeypatch):
    manager_grant(team)
    unregistered(monkeypatch, "leads.delete")
    assert clear_permission_override(api(team, "admin"), team["pending"], "leads.delete").changed
    lost(team, "removed")
    assert activate(team).changed and stored(team["pending"]) == set()


def test_a_grant_for_a_code_the_registry_lacks_that_is_still_stored_blocks(team, monkeypatch):
    manager_grant(team)
    unregistered(monkeypatch, "leads.delete")
    assert refused(lambda: activate(team)) == BLOCKED  # a manager cannot vouch for it
    assert stored(team["pending"]) == {("leads.delete", "grant", "")}


def test_an_admins_grant_for_a_code_the_registry_lacks_stands(team, monkeypatch):
    set_permission_override(api(team, "admin"), team["pending"], grant("leads.delete"))
    unregistered(monkeypatch, "leads.delete")
    assert activate(team).changed


def test_the_last_writer_of_a_grant_for_a_code_the_registry_lacks_answers_for_it(team, monkeypatch):
    manager_grant(team)
    set_permission_override(api(team, "admin"), team["pending"], deny("leads.delete"))
    set_permission_override(api(team, "admin"), team["pending"], grant("leads.delete"))
    unregistered(monkeypatch, "leads.delete")
    lost(team, "removed")  # the manager is gone, but their grant is not what stands
    assert activate(team).changed


def test_several_grantors_then_a_clear_leave_nobody_responsible(team):
    give_manager(team, grant("reports.level", "overview"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "overview"))
    set_permission_override(api(team, "admin"), team["pending"], grant("reports.level", "detailed"))
    clear_permission_override(api(team, "admin"), team["pending"], "reports.level")
    lost(team, "removed", "reports.level")
    assert activate(team).changed and stored(team["pending"]) == set()


def test_a_grant_followed_by_an_admins_deny_leaves_nobody_responsible(team):
    manager_grant(team)
    set_permission_override(api(team, "admin"), team["pending"], deny("leads.delete"))
    lost(team, "removed")
    assert activate(team).changed and not holds(team["pending"], "leads.delete")


def test_a_grant_followed_by_a_reduction_still_answers_for_what_remains(team):
    give_manager(team, grant("reports.level", "detailed"))
    set_permission_override(api(team, "manager"), team["pending"], grant("reports.level", "detailed"))
    set_permission_override(api(team, "admin"), team["pending"], grant("reports.level", "overview"))
    give_manager(team, grant("reports.level", "overview"))  # holds the lower step: still vouches
    assert activate(team).changed


def test_a_grant_followed_by_an_approval_is_the_approvers(team):
    manager_grant(team)
    lost(team, "removed")
    approve(team)
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_a_retired_grant_that_was_cleared_needs_nobody(team):
    manager_grant(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"])
    clear_permission_override(api(team, "admin"), team["pending"], "leads.delete")
    lost(team, "removed")
    assert activate(team).changed


def test_a_retired_grant_that_returns_is_the_same_as_before(team):
    manager_grant(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"])
    catalog_sync.sync(allow_reactivate=True)
    assert activate(team).changed and holds(team["pending"], "leads.delete")


def test_a_retirement_and_return_does_not_hide_a_lost_authority(team):
    manager_grant(team)
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"])
    catalog_sync.sync(allow_reactivate=True)
    lost(team, "removed")
    assert refused(lambda: activate(team)) == BLOCKED


def entry(team, seq, kind, code, old, new, actor="manager", source="api", target="pending"):
    return AccessChangeLog.objects.create(
        company=team["c1"], target=team[target], actor=team[actor], source=source, kind=kind,
        permission=Permission.objects.get(code=code) if code else None,
        old_value=old, new_value=new, sequence=seq,
    )


@pytest.mark.parametrize(
    "history",
    ["entry_out_of_order", "gap_in_the_chain", "unknown_level", "two_creations"],
)
def test_ambiguous_history_still_fails_closed(team, history):
    if history == "entry_out_of_order":
        entry(team, 1, "grant", "leads.delete", "grant", "deny")  # old value is not what was stored
    elif history == "gap_in_the_chain":
        legacy_grant(team)
        entry(team, 2, "grant", "leads.delete", "grant", "grant:x")
    elif history == "unknown_level":
        entry(team, 1, "created", None, "", "emperor", actor="admin")
    else:
        entry(team, 1, "created", None, "", "user", actor="admin")
        entry(team, 2, "created", None, "", "user", actor="admin")
    assert refused(lambda: activate(team)) == UNVERIFIABLE


def test_legacy_entries_with_several_grantors_cannot_pass(team):
    legacy_grant(team, "leads.delete")
    permission = Permission.objects.get(code="leads.edit")
    MembershipPermission.objects.create(
        membership=team["pending"], permission=permission, effect="deny", granted_by=team["admin"]
    )
    entry(team, None, "deny", "leads.edit", "", "deny", actor="admin")
    assert refused(lambda: activate(team)) == UNVERIFIABLE
    before = state(team["pending"])
    assert refused(lambda: activate(team)) == UNVERIFIABLE and state(team["pending"]) == before


def test_one_approval_settles_legacy_entries_with_several_grantors(team):
    legacy_grant(team, "leads.delete")
    MembershipPermission.objects.create(
        membership=team["pending"], permission=Permission.objects.get(code="leads.edit"),
        effect="deny", granted_by=team["admin"],
    )
    entry(team, None, "deny", "leads.edit", "", "deny", actor="admin")
    approve(team)
    assert activate(team).changed
    assert stored(team["pending"]) == {("leads.delete", "grant", ""), ("leads.edit", "deny", "")}


def test_legacy_entries_are_ignored_after_an_approval_but_later_changes_are_not(team):
    legacy_grant(team, "leads.delete")
    approve(team)
    give_manager(team, grant("seller_contacts.export"))
    set_permission_override(api(team, "manager"), team["pending"], grant("seller_contacts.export"))
    lost(team, "removed", "seller_contacts.export")
    assert refused(lambda: activate(team)) == BLOCKED  # only the post-approval grant is judged


# --- fix 4: the starting access level is recorded --------------------------------


@pytest.fixture
def invitee(team):
    def make(level="user", email="invitee@example.com"):
        member = team["member"](team["c1"], email, level, status="pending")
        team["pending"] = member
        return member
    return make


@pytest.mark.parametrize("actor", ["admin", "system"])
def test_a_membership_created_at_user_level_activates_without_approval(team, invitee, actor):
    member = invitee("user")
    who = api(team, "admin") if actor == "admin" else SYSTEM
    (log,) = record_membership_created(who, member).log_entries
    assert (log.kind, log.old_value, log.new_value, log.sequence, log.permission_id) == (
        "created", "", "user", 1, None,
    )
    assert activate(team).changed and fresh(member).joined_at is not None


def test_a_pending_membership_with_a_recorded_start_receives_later_changes(team, invitee):
    member = invitee("read_only")
    record_membership_created(api(team, "admin"), member)
    change_access_level(api(team, "manager"), member, "user")  # a raise the manager may make
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), member, grant("leads.delete"))
    assert activate(team).changed and holds(member, "leads.delete")
    assert fresh(member).access_level == "user"


def test_a_recorded_start_does_not_excuse_an_unauthorized_change(team, invitee, monkeypatch):
    member = invitee("user")
    record_membership_created(api(team, "admin"), member)
    with old_rules(monkeypatch):
        set_permission_override(api(team, "manager"), member, grant("leads.delete"))
    assert refused(lambda: activate(team)) == BLOCKED
    approve(team)
    assert activate(team).changed


def test_an_unauthorized_level_raise_after_a_recorded_start_still_blocks(team, invitee, monkeypatch):
    member = invitee("read_only")
    record_membership_created(api(team, "admin"), member)
    give_manager(team, deny("leads.create"))
    with old_rules(monkeypatch):
        change_access_level(api(team, "manager"), member, "user")
    assert refused(lambda: activate(team)) == BLOCKED


def test_an_unlogged_level_change_after_a_recorded_start_is_caught(team, invitee):
    """Inference alone would take the raised level as the start; the record does not."""
    member = invitee("read_only")
    record_membership_created(api(team, "admin"), member)
    CompanyMembership.objects.filter(pk=member.pk).update(access_level="user")  # out of band
    assert refused(lambda: activate(team)) == UNVERIFIABLE


def test_a_membership_created_as_admin_is_the_creators_act(team, invitee):
    member = invitee("admin")
    record_membership_created(api(team, "admin"), member)
    assert activate(team).changed
    # ... and only while the creator is still an active Admin.
    other = invitee("admin", "second@example.com")
    record_membership_created(api(team, "admin2"), other)
    change_access_level(SYSTEM, team["admin2"], "user")
    assert refused(lambda: activate(team)) == BLOCKED
    approve(team)
    assert activate(team).changed


def test_a_membership_created_as_admin_without_a_record_still_needs_approval(team, invitee):
    invitee("admin")
    assert refused(lambda: activate(team)) == UNVERIFIABLE  # inference cannot explain it
    approve(team)
    assert activate(team).changed


def test_a_manager_cannot_record_a_start_and_so_cannot_make_an_admin_start(team, invitee):
    member = invitee("admin")
    assert refused(lambda: record_membership_created(api(team, "manager"), member), AccessDenied) in (
        "not_authorized", "only_admin_manages_admin")
    assert not AccessChangeLog.objects.filter(kind="created").exists()


def test_a_start_is_recorded_once_and_only_first(team, invitee):
    member = invitee("user")
    record_membership_created(api(team, "admin"), member)
    assert refused(lambda: record_membership_created(api(team, "admin"), member)) == "not_new"
    other = invitee("user", "newbie@example.com")
    set_permission_override(api(team, "admin"), other, deny("leads.edit"))
    assert refused(lambda: record_membership_created(api(team, "admin"), other)) == "not_new"
    assert refused(lambda: record_membership_created(api(team, "admin"), team["user"])) == "not_new"


def test_a_record_cannot_be_slipped_in_later(team, invitee):
    member = invitee("user")
    set_permission_override(api(team, "admin"), member, deny("leads.edit"))
    entry(team, 2, "created", None, "", "admin", actor="admin")  # forged late "start"
    assert refused(lambda: activate(team)) == UNVERIFIABLE


def test_a_recorded_start_in_another_company_is_not_possible(team, invitee):
    outsider = team["member"](team["c2"], "outsider@example.com", "user", status="pending")
    assert refused(lambda: record_membership_created(api(team, "admin"), outsider), AccessDenied) == "cross_company"


def test_legacy_pending_members_without_a_record_are_handled_as_before(team):
    manager_grant(team)
    lost(team, "removed")
    assert refused(lambda: activate(team)) == BLOCKED
    legacy = team["member"](team["c1"], "legacy@example.com", "user", status="pending")
    assert set_membership_status(api(team, "admin"), legacy, "active").changed  # nothing to explain


# --- the review snapshot: version and history from one statement ------------------------


def review(team, target="pending"):
    return review_pending_access(team["c1"].pk, team[target])


def test_a_review_returns_the_history_and_the_version_together(team):
    assert review(team).version == 0 and review(team).entries == ()
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    change_access_level(api(team, "admin"), team["pending"], "read_only")
    result = review(team)
    assert result.version == 2 == pending_access_version(team["pending"])
    assert [(e.sequence, e.kind, e.permission) for e in result.entries] == [
        (1, "grant", "leads.delete"), (2, "access_level", None),
    ]
    assert (result.entries[0].old_value, result.entries[0].new_value) == ("", "grant")
    assert result.entries[0].actor_id == team["manager"].pk and result.entries[0].source == "api"


def test_a_review_is_one_statement(team):
    give_manager(team, grant("leads.delete"))
    set_permission_override(api(team, "manager"), team["pending"], grant("leads.delete"))
    with CaptureQueriesContext(connection) as queries:
        result = review(team)
    assert len(queries) == 1 and result.version == 1  # version and history: the same rows


def test_the_version_is_always_taken_from_the_returned_entries(team):
    for code in ("leads.edit", "leads.view", "ai.bot"):
        set_permission_override(api(team, "admin"), team["pending"], deny(code))
        result = review(team)
        assert result.version == max(e.sequence for e in result.entries) == len(result.entries)


def test_a_review_puts_unordered_legacy_rows_first_and_keeps_them_out_of_the_version(team):
    legacy_grant(team)  # a row and an entry with no sequence
    set_permission_override(api(team, "admin"), team["pending"], deny("leads.edit"))
    result = review(team)
    assert [e.sequence for e in result.entries] == [None, 1]
    assert result.version == 1 == pending_access_version(team["pending"])
    only_legacy = review(team, "user")
    assert only_legacy.entries == () and only_legacy.version == 0


def test_a_review_is_scoped_to_the_company(team):
    assert refused(lambda: review_pending_access(team["c2"].pk, team["pending"])) == "target_not_found"
    set_permission_override(api(team, "admin"), team["pending"], deny("leads.edit"))
    # Another company's id never returns this member's rows, with or without history.
    assert refused(lambda: review_pending_access(team["c2"].pk, team["pending"])) == "target_not_found"
    assert review_pending_access(team["c1"].pk, team["pending"].pk).version == 1


def test_a_review_version_approves_and_goes_stale_like_any_other(team):
    manager_grant(team)
    seen = review(team)
    assert approve_pending_access(api(team, "admin"), team["pending"], seen.version).changed
    after = review(team)
    assert after.version == seen.version + 2 and [e.kind for e in after.entries[-2:]] == ["approved"] * 2
    assert refused(lambda: approve_pending_access(api(team, "admin2"), team["pending"], seen.version)) == STALE
