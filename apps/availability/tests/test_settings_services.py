"""
Stage 11.4 Phase 2b, service level: ``update_availability_settings`` and ``set_unavailable``.

The authorization matrix, inactive and cross-company members, suspension, the version, no-ops,
validation of the seven days, time zones, the audit rows, ``availability_at`` and Stage 11.3
removal. The API (``test_settings_api.py``) reaches the same services.
"""

import uuid
from datetime import UTC, datetime, time

import pytest
from django.utils import timezone

from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import MembershipPermission, Permission
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role
from apps.availability import write_services as ws
from apps.availability.models import AvailabilityChangeLog, MemberAvailability, MemberWorkingHours
from apps.availability.services import availability_at, get_settings
from apps.members import removal

from .support import hours, settings_for

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
MANAGE = "team.manage_availability"


@pytest.fixture
def team(svc):
    """svc plus two availability managers (Users granted MANAGE by an Admin) and a plain User."""
    s = svc
    s["avm"] = s["member"](s["c1"], "avm@example.com", "user")
    s["avm2"] = s["member"](s["c1"], "avm2@example.com", "user")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    for who in ("avm", "avm2"):
        MembershipPermission.objects.create(membership=s[who], permission=s["catalog"][MANAGE], effect="grant")
    return s


def version(member):
    return ws.settings_version(member.pk, get_settings(member))


def go(s, actor, target, value=True):
    actor = actor if isinstance(actor, Actor) else Actor.api(s[actor])
    return ws.set_unavailable(actor, s["c1"].pk, s[target].pk if isinstance(target, str) else target, value)


def patch(s, actor, target, **fields):
    actor = actor if isinstance(actor, Actor) else Actor.api(s[actor])
    member = s[target] if isinstance(target, str) else target
    fields.setdefault("expected_version", version(member))
    return ws.update_availability_settings(actor, member.company_id, member.pk, **fields)


def week(**days):
    """Seven disabled days, with ``days`` overriding: d0=("09:00", "17:00") enables Monday."""
    out = []
    for d in range(7):
        spec = days.get(f"d{d}")
        if spec is None:
            out.append({"weekday": d, "enabled": False, "start_time": None, "end_time": None})
        elif len(spec) == 3:
            out.append({"weekday": d, "enabled": spec[2], "start_time": spec[0], "end_time": spec[1]})
        else:
            out.append({"weekday": d, "enabled": True, "start_time": spec[0], "end_time": spec[1]})
    return out


def log():
    return list(AvailabilityChangeLog.objects.order_by("created_at", "kind"))


def refused(exc_type, code, fn, *args, **kwargs):
    with pytest.raises(exc_type) as info:
        fn(*args, **kwargs)
    assert info.value.code == code
    return info.value


# --- the authorization matrix ------------------------------------------------------------------

OK = None
MATRIX = [
    # actor, target, refusal code (None: allowed)
    ("admin", "admin", OK), ("admin", "admin2", OK), ("admin", "user", OK), ("admin", "avm", OK), ("admin", "ro", OK),
    ("avm", "avm", OK), ("avm", "user", OK), ("avm", "avm2", OK), ("avm", "ro", OK),
    ("avm", "admin", "only_admin_manages_admin"), ("avm", "admin2", "only_admin_manages_admin"),
    ("user", "user", OK), ("user", "user2", "not_authorized"), ("user", "avm", "not_authorized"),
    ("user", "ro", "not_authorized"), ("user", "admin", "not_authorized"),
    ("manager", "user", "not_authorized"),  # team.manage_access is not team.manage_availability
    ("ro", "ro", "read_only_cannot_modify"), ("ro", "user", "read_only_cannot_modify"),
    ("ro", "admin", "read_only_cannot_modify"),
]


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_set_unavailable_follows_the_matrix(team, actor, target, code):
    if code is None:
        assert go(team, actor, target).changed
        assert MemberAvailability.objects.get(membership=team[target]).unavailable_since is not None
    else:
        refused(AccessDenied, code, go, team, actor, target)
        assert not MemberAvailability.objects.exists() and not AvailabilityChangeLog.objects.exists()


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_settings_follow_the_matrix(team, actor, target, code):
    if code is None:
        assert patch(team, actor, target, use_own_hours=True).changed
    else:
        refused(AccessDenied, code, patch, team, actor, target, use_own_hours=True)
        assert not MemberAvailability.objects.exists() and not AvailabilityChangeLog.objects.exists()


def test_a_read_only_member_holding_a_stored_grant_still_cannot_modify(team):
    MembershipPermission.objects.create(membership=team["ro"], permission=team["catalog"][MANAGE], effect="grant")
    refused(AccessDenied, "read_only_cannot_modify", go, team, "ro", "user")


def test_job_roles_grant_nothing(team):
    manager_role = JobRole.objects.create(company=team["c1"], name="Manager", slug="manager")
    assign_job_role(team["user"], manager_role)
    refused(AccessDenied, "not_authorized", go, team, "user", "user2")


def test_a_denied_or_retired_grant_does_not_count(team):
    MembershipPermission.objects.filter(membership=team["avm"]).update(effect="deny")
    refused(AccessDenied, "not_authorized", go, team, "avm", "user")
    MembershipPermission.objects.filter(membership=team["avm"]).update(effect="grant")
    Permission.objects.filter(code=MANAGE).update(is_active=False)
    refused(AccessDenied, "not_authorized", go, team, "avm", "user")


def test_the_permission_is_read_under_the_lock_not_from_the_caller(team):
    """A grant removed after the actor instance was loaded no longer authorizes."""
    actor = Actor.api(team["avm"])
    MembershipPermission.objects.filter(membership=team["avm"]).delete()
    refused(AccessDenied, "not_authorized", go, team, actor, "user")


def test_the_access_level_is_read_under_the_lock(team):
    actor = Actor.api(team["admin2"])
    CompanyMembership.objects.filter(pk=team["admin2"].pk).update(access_level="read_only")
    refused(AccessDenied, "read_only_cannot_modify", go, team, actor, "user")


def test_system_and_operator_actors_are_trusted(team):
    assert go(team, SYSTEM, "admin").changed
    operator = User.objects.create_superuser(email="op@example.com", password="pw-12345!xyzw")
    entry = go(team, Actor.django_admin(operator), "admin", False).log_entries[0]
    assert (entry.source, entry.actor_id, entry.operator_id) == ("django_admin", None, operator.pk)


def test_an_operator_without_the_operator_permission_is_refused(team):
    staff = User.objects.create_user(email="staff@example.com", password="pw-12345!xyzw", is_staff=True)
    refused(AccessDenied, "operator_not_authorized", go, team, Actor.django_admin(staff), "user")


# --- who can be a target, who can act ----------------------------------------------------------


@pytest.mark.parametrize("state", ["pending", "removed", "disabled", "other_company", "unknown"])
def test_only_active_members_of_active_accounts_of_the_company_are_targets(team, state):
    target = {
        "pending": lambda: team["member"](team["c1"], "p@example.com", "user", status="pending"),
        "removed": lambda: team["member"](team["c1"], "r@example.com", "user", status="removed"),
        "disabled": lambda: team["user2"],
        "other_company": lambda: team["other"],
        "unknown": lambda: None,
    }[state]()
    if state == "disabled":
        User.objects.filter(pk=target.user_id).update(is_active=False)
    membership_id = target.pk if target else uuid.uuid4()
    refused(AccessValidationError, "member_not_found", ws.set_unavailable, Actor.api(team["admin"]), team["c1"].pk,
            membership_id, True)
    refused(AccessValidationError, "member_not_found", ws.update_availability_settings, Actor.api(team["admin"]),
            team["c1"].pk, membership_id, expected_version="0" * 64, use_own_hours=True)
    assert not MemberAvailability.objects.exists()


@pytest.mark.parametrize("state", ["removed", "pending", "disabled"])
def test_an_inactive_actor_is_refused(team, state):
    actor = Actor.api(team["admin2"])
    if state == "disabled":
        User.objects.filter(pk=team["admin2"].user_id).update(is_active=False)
    else:
        CompanyMembership.objects.filter(pk=team["admin2"].pk).update(status=state)
    refused(AccessDenied, "actor_inactive", go, team, actor, "user")


def test_an_actor_from_another_company_is_refused(team):
    refused(AccessDenied, "cross_company", go, team, Actor.api(team["other"]), "user")


@pytest.mark.parametrize("actor", ["admin", "user", "system"])
def test_a_suspended_company_refuses_every_write(team, actor):
    Company.objects.filter(pk=team["c1"].pk).update(status=Company.Status.SUSPENDED)
    who = SYSTEM if actor == "system" else actor
    refused(AccessDenied, "company_suspended", go, team, who, "user")
    refused(AccessDenied, "company_suspended", ws.update_availability_settings,
            SYSTEM if actor == "system" else Actor.api(team[actor]), team["c1"].pk, team["user"].pk,
            expected_version=version(team["user"]), use_own_hours=True)
    assert not MemberAvailability.objects.exists()


# --- the version ------------------------------------------------------------------------------


def test_a_stale_version_is_refused_after_authorization_and_nothing_is_written(team):
    old = version(team["user"])
    patch(team, "user", "user", use_own_hours=True)
    before = (list(MemberAvailability.objects.values()), len(log()))
    refused(AccessValidationError, "stale_version", patch, team, "user", "user", expected_version=old, timezone="Asia/Karachi")
    assert (list(MemberAvailability.objects.values()), len(log())) == before


def test_authorization_is_reported_before_a_stale_version(team):
    refused(AccessDenied, "not_authorized", patch, team, "user", "user2", expected_version="f" * 64, use_own_hours=True)


def test_going_unavailable_does_not_change_the_version(team):
    before = version(team["user"])
    go(team, "user", "user")
    assert version(team["user"]) == before
    assert patch(team, "user", "user", expected_version=before, use_own_hours=True).changed


def test_the_version_changes_with_every_setting_and_ignores_the_company_zone(team):
    seen = {version(team["user"])}
    patch(team, "user", "user", use_own_hours=True)
    seen.add(version(team["user"]))
    patch(team, "user", "user", timezone="Asia/Karachi")
    seen.add(version(team["user"]))
    patch(team, "user", "user", working_hours=week(d0=("09:00", "17:00")))
    seen.add(version(team["user"]))
    patch(team, "user", "user", working_hours=week(d0=("09:00", "17:00", False)))
    seen.add(version(team["user"]))
    assert len(seen) == 5
    current = version(team["user"])
    Company.objects.filter(pk=team["c1"].pk).update(timezone="Europe/Paris")
    assert version(CompanyMembership.objects.get(pk=team["user"].pk)) == current


def test_the_version_is_per_member(team):
    assert version(team["user"]) != version(team["user2"])
    refused(AccessValidationError, "stale_version", patch, team, "admin", "user", expected_version=version(team["user2"]),
            use_own_hours=True)


@pytest.mark.parametrize("bad", [None, "", "abc", "F" * 64, "0" * 63, "0" * 65, 7])
def test_a_malformed_version_is_invalid(team, bad):
    refused(AccessValidationError, "invalid_request", patch, team, "user", "user", expected_version=bad)


# --- no-ops -----------------------------------------------------------------------------------


def test_nothing_to_change_is_a_successful_no_op_that_writes_nothing(team):
    result = patch(team, "user", "user")
    assert not result.changed and result.log_entries == ()
    assert not MemberAvailability.objects.exists() and not MemberWorkingHours.objects.exists() and not log()


def test_sending_the_current_values_writes_nothing(team):
    patch(team, "user", "user", use_own_hours=True, timezone="Asia/Karachi", working_hours=week(d0=("09:00", "17:00")))
    count, stamp = len(log()), MemberAvailability.objects.get().updated_at
    result = patch(team, "user", "user", use_own_hours=True, timezone="Asia/Karachi",
                   working_hours=week(d0=("09:00", "17:00")))
    assert not result.changed and len(log()) == count
    assert MemberAvailability.objects.get().updated_at == stamp


def test_the_default_values_need_no_row(team):
    """Defaults sent to a member with no row: nothing to write (a missing day is a disabled one)."""
    assert not patch(team, "user", "user", use_own_hours=False, timezone="", working_hours=week()).changed
    assert not MemberAvailability.objects.exists() and not MemberWorkingHours.objects.exists()


def test_going_unavailable_twice_writes_once_and_keeps_the_first_time(team):
    go(team, "user", "user")
    since = MemberAvailability.objects.get().unavailable_since
    assert not go(team, "user", "user").changed
    assert MemberAvailability.objects.get().unavailable_since == since
    assert [e.kind for e in log()] == ["went_unavailable"]


def test_coming_back_when_available_writes_nothing(team):
    assert not go(team, "user", "user", False).changed
    assert not MemberAvailability.objects.exists() and not log()


@pytest.mark.parametrize("bad", ["true", 1, None, 0])
def test_unavailable_must_be_a_bool(team, bad):
    refused(AccessValidationError, "invalid_request", go, team, "user", "user", bad)


# --- the seven days ---------------------------------------------------------------------------


def stored_week(member):
    return {
        r.weekday: (r.enabled, r.start_time, r.end_time)
        for r in MemberWorkingHours.objects.filter(membership=member)
    }


def test_a_full_week_is_saved_monday_first(team):
    patch(team, "user", "user", use_own_hours=True,
          working_hours=week(d0=("09:00", "17:00"), d4=("08:30", "12:15"), d6=("10:00", "11:00", False)))
    assert stored_week(team["user"]) == {
        0: (True, time(9), time(17)), 4: (True, time(8, 30), time(12, 15)), 6: (False, time(10), time(11)),
    }
    days = get_settings(team["user"]).working_hours
    assert [d.weekday for d in days] == list(range(7)) and days[0].enabled and not days[6].enabled


def test_a_disabled_day_keeps_its_times_and_null_clears_them(team):
    patch(team, "user", "user", working_hours=week(d2=("09:00", "17:00")))
    patch(team, "user", "user", working_hours=week(d2=("09:00", "17:00", False)))
    assert stored_week(team["user"])[2] == (False, time(9), time(17))
    patch(team, "user", "user", working_hours=week())
    assert stored_week(team["user"])[2] == (False, None, None)


def test_switching_own_hours_off_keeps_the_days(team):
    patch(team, "user", "user", use_own_hours=True, working_hours=week(d0=("09:00", "17:00")))
    patch(team, "user", "user", use_own_hours=False)
    assert stored_week(team["user"])[0] == (True, time(9), time(17))
    assert get_settings(team["user"]).use_own_hours is False


def mutate(days, index, **changes):
    days[index] = {**days[index], **changes}
    return days


@pytest.mark.parametrize("make, code", [
    (lambda: week()[:6], "working_hours_incomplete"),
    (lambda: [], "working_hours_incomplete"),
    (lambda: week() + [week()[0]], "duplicate_weekday"),
    (lambda: mutate(week(), 6, weekday=0), "duplicate_weekday"),
    (lambda: mutate(week(), 6, weekday=7), "invalid_weekday"),
    (lambda: mutate(week(), 6, weekday=-1), "invalid_weekday"),
    (lambda: mutate(week(), 0, weekday=True), "invalid_weekday"),
    (lambda: mutate(week(), 0, weekday="0"), "invalid_weekday"),
    (lambda: mutate(week(), 0, enabled="yes"), "invalid_working_hours"),
    (lambda: mutate(week(), 0, enabled=True), "times_required"),
    (lambda: mutate(week(), 0, enabled=True, start_time="09:00"), "times_required"),
    (lambda: mutate(week(), 0, start_time="09:00"), "times_required"),
    (lambda: mutate(week(), 0, enabled=True, start_time="17:00", end_time="09:00"), "start_not_before_end"),
    (lambda: mutate(week(), 0, enabled=True, start_time="09:00", end_time="09:00"), "start_not_before_end"),
    (lambda: mutate(week(), 0, enabled=False, start_time="17:00", end_time="09:00"), "start_not_before_end"),
    (lambda: mutate(week(), 0, enabled=True, start_time="09:00:00", end_time="17:00"), "seconds_not_allowed"),
    (lambda: mutate(week(), 0, enabled=True, start_time="09:00", end_time="17:00:30"), "seconds_not_allowed"),
    (lambda: mutate(week(), 0, enabled=False, start_time="09:00:00.5", end_time="17:00"), "seconds_not_allowed"),
    (lambda: mutate(week(), 0, enabled=True, start_time="9:00", end_time="17:00"), "invalid_time"),
    (lambda: mutate(week(), 0, enabled=True, start_time="24:00", end_time="23:00"), "invalid_time"),
    (lambda: mutate(week(), 0, enabled=True, start_time="09:60", end_time="17:00"), "invalid_time"),
    (lambda: mutate(week(), 0, enabled=True, start_time=900, end_time="17:00"), "invalid_time"),
    (lambda: mutate(week(), 0, enabled=True, start_time=" 09:00", end_time="17:00"), "invalid_time"),
    (lambda: mutate(week(), 0, note="x"), "unknown_field"),
    (lambda: [{k: v for k, v in d.items() if k != "end_time"} for d in week()], "invalid_working_hours"),
    (lambda: ["monday"] * 7, "invalid_working_hours"),
    (lambda: {"0": {}}, "invalid_working_hours"),
    (lambda: None, "invalid_working_hours"),
])
def test_invalid_weeks_are_refused_before_anything_is_locked_or_written(team, make, code):
    refused(AccessValidationError, code, patch, team, "user", "user", working_hours=make())
    assert not MemberWorkingHours.objects.exists() and not log()


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_use_own_hours_must_be_a_bool(team, bad):
    refused(AccessValidationError, "invalid_request", patch, team, "user", "user", use_own_hours=bad)


# --- time zones -------------------------------------------------------------------------------


def test_a_member_zone_is_used_and_empty_falls_back_to_the_company(team):
    Company.objects.filter(pk=team["c1"].pk).update(timezone="America/New_York")
    target = CompanyMembership.objects.get(pk=team["user"].pk)
    patch(team, "user", target, timezone="Asia/Karachi")
    s = get_settings(target)
    assert (s.timezone, s.effective_timezone, s.timezone_source) == ("Asia/Karachi", "Asia/Karachi", "member")
    patch(team, "user", target, timezone="")
    s = get_settings(target)
    assert (s.timezone, s.effective_timezone, s.timezone_source) == ("", "America/New_York", "company")


@pytest.mark.parametrize("bad", ["Mars/Base", " UTC", "UTC ", "Asia/" + "x" * 60, None, 5, "../etc/passwd"])
def test_invalid_zones_are_refused(team, bad):
    refused(AccessValidationError, "invalid_timezone", patch, team, "user", "user", timezone=bad)


# --- audit ------------------------------------------------------------------------------------


def test_hours_and_zone_in_one_patch_write_two_rows_with_snapshots_and_identity(team):
    result = patch(team, "avm", "user", use_own_hours=True, timezone="Asia/Karachi",
                   working_hours=week(d0=("09:00", "17:00"), d3=("10:00", "11:00", False)))
    hours_row, zone_row = result.log_entries
    assert (hours_row.kind, zone_row.kind) == ("hours_changed", "timezone_changed")
    assert hours_row.old_value == {
        "use_own_hours": False,
        "days": {"0": {"enabled": False, "start_time": None, "end_time": None},
                 "3": {"enabled": False, "start_time": None, "end_time": None}},
    }
    assert hours_row.new_value == {
        "use_own_hours": True,
        "days": {"0": {"enabled": True, "start_time": "09:00", "end_time": "17:00"},
                 "3": {"enabled": False, "start_time": "10:00", "end_time": "11:00"}},
    }
    assert (zone_row.old_value, zone_row.new_value) == ({"timezone": ""}, {"timezone": "Asia/Karachi"})
    for row in result.log_entries:
        assert (row.company_id, row.target_id, row.actor_id, row.operator_id, row.source, row.time_off_id) == (
            team["c1"].pk, team["user"].pk, team["avm"].pk, None, "api", None)
    assert len(log()) == 2


def test_only_what_changed_is_in_the_snapshot(team):
    patch(team, "user", "user", working_hours=week(d0=("09:00", "17:00"), d1=("09:00", "17:00")))
    row = patch(team, "user", "user", working_hours=week(d0=("09:00", "17:00"), d1=("09:00", "18:00"))).log_entries[0]
    assert row.old_value == {"days": {"1": {"enabled": True, "start_time": "09:00", "end_time": "17:00"}}}
    assert row.new_value == {"days": {"1": {"enabled": True, "start_time": "09:00", "end_time": "18:00"}}}
    row = patch(team, "user", "user", use_own_hours=True).log_entries[0]
    assert (row.kind, row.old_value, row.new_value) == ("hours_changed", {"use_own_hours": False}, {"use_own_hours": True})


def test_going_unavailable_and_back_are_logged(team):
    on = go(team, "user", "user").log_entries[0]
    since = MemberAvailability.objects.get().unavailable_since
    off = go(team, "admin", "user", False).log_entries[0]
    assert (on.kind, on.old_value, on.new_value) == ("went_unavailable", {"unavailable_since": None},
                                                     {"unavailable_since": since.isoformat()})
    assert (off.kind, off.old_value, off.new_value) == ("back_available", {"unavailable_since": since.isoformat()},
                                                        {"unavailable_since": None})
    assert (on.actor_id, off.actor_id) == (team["user"].pk, team["admin"].pk)


def test_a_system_change_records_no_actor(team):
    row = go(team, SYSTEM, "user").log_entries[0]
    assert (row.source, row.actor_id, row.operator_id) == ("system", None, None)


def test_a_failed_change_rolls_back_the_settings_and_the_log(team, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(ws, "_log", boom)
    with pytest.raises(RuntimeError):
        patch(team, "user", "user", use_own_hours=True, working_hours=week(d0=("09:00", "17:00")))
    assert not MemberAvailability.objects.exists() and not MemberWorkingHours.objects.exists() and not log()


# --- what availability_at sees ------------------------------------------------------------------


MONDAY_10_UTC = datetime(2030, 1, 7, 10, 0, tzinfo=UTC)  # a Monday


def test_availability_at_reflects_go_unavailable_for_new_leads_only(team):
    go(team, "user", "user")
    at = availability_at(team["user"], MONDAY_10_UTC)
    assert at.manually_unavailable and not at.accepts_new_leads and at.accepts_appointments
    go(team, "user", "user", False)
    assert availability_at(team["user"], MONDAY_10_UTC).accepts_new_leads


def test_availability_at_reflects_hours_and_zone(team):
    patch(team, "user", "user", use_own_hours=True, timezone="Asia/Karachi", working_hours=week(d0=("09:00", "17:00")))
    at = availability_at(team["user"], MONDAY_10_UTC)  # 15:00 in Karachi
    assert (at.effective_timezone, at.within_hours, at.accepts_appointments) == ("Asia/Karachi", True, True)
    patch(team, "user", "user", timezone="UTC")  # 10:00 UTC is still inside 09:00-17:00
    assert availability_at(team["user"], MONDAY_10_UTC).within_hours is True
    patch(team, "user", "user", working_hours=week(d0=("11:00", "17:00")))
    at = availability_at(team["user"], MONDAY_10_UTC)
    assert at.within_hours is False and not at.accepts_appointments and at.accepts_new_leads
    patch(team, "user", "user", use_own_hours=False)
    assert availability_at(team["user"], MONDAY_10_UTC).within_hours is None


# --- Stage 11.3 removal stays independent ---------------------------------------------------------


def removal_version(member):
    member.refresh_from_db()
    return removal.removal_version(member, removal.holdings(member))


def test_availability_changes_do_not_change_the_removal_version(team):
    before = removal_version(team["user"])
    go(team, "user", "user")
    patch(team, "user", "user", use_own_hours=True, timezone="Asia/Karachi", working_hours=week(d0=("09:00", "17:00")))
    assert removal_version(team["user"]) == before


def test_a_removed_member_keeps_their_rows_and_can_no_longer_be_changed(team):
    go(team, "user", "user")
    count = MemberAvailability.objects.count()
    removal.remove_member(Actor.api(team["admin"]), team["c1"].pk, team["user"].pk,
                          expected_version=removal_version(team["user"]))
    assert MemberAvailability.objects.count() == count
    refused(AccessValidationError, "member_not_found", go, team, "admin", "user", False)


def test_existing_rows_from_phase_1_are_respected(team):
    """Rows created before Phase 2 (helpers, admin, migrations) are read and changed in place."""
    settings_for(team["user"], use_own_hours=True, unavailable_since=timezone.now())
    hours(team["user"], 1, time(9), time(17))
    result = patch(team, "user", "user", working_hours=week(d1=("09:00", "17:00")))
    assert not result.changed
    assert MemberWorkingHours.objects.filter(membership=team["user"]).count() == 1
    assert go(team, "user", "user", False).changed
