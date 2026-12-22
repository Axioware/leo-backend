"""
Stage 11.4 Phase 2c, service level: ``create_time_off``, ``edit_time_off``, ``cancel_time_off``.

"Now" is pinned (``time_off._now``) to 2030-06-15 12:00 UTC, so "today" does not depend on when
the tests run. ``created_at`` / ``cancelled_at`` keep the real clock (a cancellation is never
before its creation).
"""

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import MembershipPermission
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import assign_job_role
from apps.availability import time_off as to
from apps.availability import write_services as ws
from apps.availability.models import AvailabilityChangeLog, MemberTimeOff
from apps.availability.services import availability_at, get_settings
from apps.members import removal

from .support import settings_for, time_off

pytestmark = pytest.mark.django_db

NOW = datetime(2030, 6, 15, 12, 0, tzinfo=UTC)
TODAY = date(2030, 6, 15)
D = timedelta(days=1)
SYSTEM = Actor.system()
MANAGE = "team.manage_availability"


@pytest.fixture(autouse=True)
def pinned_now(monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: NOW)


@pytest.fixture
def team(svc):
    s = svc
    s["avm"] = s["member"](s["c1"], "avm@example.com", "user")
    s["avm2"] = s["member"](s["c1"], "avm2@example.com", "user")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    for who in ("avm", "avm2"):
        MembershipPermission.objects.create(membership=s[who], permission=s["catalog"][MANAGE], effect="grant")
    return s


def actor_of(s, who):
    return who if isinstance(who, Actor) else Actor.api(s[who])


def create(s, who, target, starts_on=TODAY + 10 * D, ends_on=..., effect="no_new_leads", note=""):
    target = s[target] if isinstance(target, str) else target
    return to.create_time_off(actor_of(s, who), s["c1"].pk, getattr(target, "pk", target),
                              starts_on=starts_on, ends_on=starts_on if ends_on is ... else ends_on, effect=effect, note=note)


def edit(s, who, entry, **fields):
    entry.refresh_from_db()
    fields.setdefault("expected_version", to.time_off_version(entry))
    return to.edit_time_off(actor_of(s, who), s["c1"].pk, entry.membership_id, entry.pk, **fields)


def cancel(s, who, entry, expected_version=None):
    entry.refresh_from_db()
    return to.cancel_time_off(actor_of(s, who), s["c1"].pk, entry.membership_id, entry.pk,
                              expected_version=expected_version or to.time_off_version(entry))


def refused(exc_type, code, fn, *args, **kwargs):
    with pytest.raises(exc_type) as info:
        fn(*args, **kwargs)
    assert info.value.code == code


def logs():
    return list(AvailabilityChangeLog.objects.order_by("created_at"))


# --- authorization (Phase 2b's matrix, from the same code) -------------------------------------

MATRIX = [
    ("admin", "admin", None), ("admin", "admin2", None), ("admin", "user", None), ("admin", "ro", None),
    ("avm", "avm", None), ("avm", "user", None), ("avm", "avm2", None), ("avm", "ro", None),
    ("avm", "admin", "only_admin_manages_admin"),
    ("user", "user", None), ("user", "user2", "not_authorized"), ("user", "admin", "not_authorized"),
    ("manager", "user", "not_authorized"),
    ("ro", "ro", "read_only_cannot_modify"), ("ro", "user", "read_only_cannot_modify"),
]


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_create_follows_the_matrix(team, actor, target, code):
    if code is None:
        entry, result = create(team, actor, target)
        assert result.changed and entry.membership_id == team[target].pk
    else:
        refused(AccessDenied, code, create, team, actor, target)
        assert not MemberTimeOff.objects.exists() and not logs()


@pytest.mark.parametrize("actor, target, code", MATRIX)
def test_edit_and_cancel_follow_the_matrix(team, actor, target, code):
    entry = time_off(team[target], TODAY + 10 * D)
    if code is None:
        assert edit(team, actor, entry, note="x")[1].changed
        assert cancel(team, actor, entry)[0].cancelled_at is not None
    else:
        refused(AccessDenied, code, edit, team, actor, entry, note="x")
        refused(AccessDenied, code, cancel, team, actor, entry)
        entry.refresh_from_db()
        assert entry.note == "" and entry.cancelled_at is None and not logs()


def test_job_roles_grant_nothing(team):
    assign_job_role(team["user"], JobRole.objects.create(company=team["c1"], name="Manager", slug="manager"))
    refused(AccessDenied, "not_authorized", create, team, "user", "user2")


def test_a_suspended_company_refuses_every_write(team):
    entry = time_off(team["user"], TODAY + 10 * D)
    Company.objects.filter(pk=team["c1"].pk).update(status=Company.Status.SUSPENDED)
    for who in ("admin", SYSTEM):
        refused(AccessDenied, "company_suspended", create, team, who, "user")
        refused(AccessDenied, "company_suspended", edit, team, who, entry, note="x")
        refused(AccessDenied, "company_suspended", cancel, team, who, entry)
    assert MemberTimeOff.objects.count() == 1 and not logs()


@pytest.mark.parametrize("state", ["pending", "removed", "disabled", "other_company", "unknown"])
def test_only_active_members_are_targets(team, state):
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
    refused(AccessValidationError, "member_not_found", to.create_time_off, Actor.api(team["admin"]), team["c1"].pk,
            membership_id, starts_on=TODAY, ends_on=TODAY, effect="no_new_leads")
    if target is not None:
        entry = time_off(target, TODAY + D)
        refused(AccessValidationError, "member_not_found", to.cancel_time_off, Actor.api(team["admin"]),
                team["c1"].pk, membership_id, entry.pk, expected_version=to.time_off_version(entry))


def test_an_inactive_actor_is_refused(team):
    actor = Actor.api(team["admin2"])
    CompanyMembership.objects.filter(pk=team["admin2"].pk).update(status="removed")
    refused(AccessDenied, "actor_inactive", create, team, actor, "user")


def test_another_members_or_companys_entry_is_not_found(team):
    mine = time_off(team["user"], TODAY + D)
    foreign = time_off(team["other"], TODAY + D)
    for entry in (mine, foreign):
        refused(AccessValidationError, "time_off_not_found", to.edit_time_off, Actor.api(team["admin"]),
                team["c1"].pk, team["user2"].pk, entry.pk, expected_version=to.time_off_version(entry), note="x")
    refused(AccessValidationError, "time_off_not_found", to.cancel_time_off, Actor.api(team["admin"]),
            team["c1"].pk, team["user"].pk, foreign.pk, expected_version=to.time_off_version(foreign))
    refused(AccessValidationError, "time_off_not_found", to.cancel_time_off, Actor.api(team["admin"]),
            team["c1"].pk, team["user"].pk, uuid.uuid4(), expected_version="0" * 64)


# --- creation rules --------------------------------------------------------------------------------


@pytest.mark.parametrize("starts_on, ends_on, code", [
    (TODAY - D, TODAY, "backdated"),
    (TODAY, TODAY - D, "dates_out_of_order"),
    (TODAY, TODAY + 366 * D, "too_long"),  # 367 days
    (date(2032, 6, 16), date(2032, 6, 16), "too_far_ahead"),
])
def test_creation_limits(team, starts_on, ends_on, code):
    refused(AccessValidationError, code, create, team, "user", "user", starts_on, ends_on)
    assert not MemberTimeOff.objects.exists()


@pytest.mark.parametrize("starts_on, ends_on", [
    (TODAY, TODAY),  # today is allowed
    (TODAY, TODAY + 365 * D),  # 366 days
    (date(2032, 6, 15), date(2032, 6, 15)),  # exactly two years ahead
])
def test_creation_boundaries_are_allowed(team, starts_on, ends_on):
    entry, _ = create(team, "user", "user", starts_on, ends_on)
    assert (entry.starts_on, entry.ends_on) == (starts_on, ends_on)


def test_two_years_from_29_february_is_28_february():
    assert to._years_later(date(2028, 2, 29), 2) == date(2030, 2, 28)


@pytest.mark.parametrize("bad", ["2030-6-20", "2030-02-30", "20300620", "2030-06-20T00:00", 20300620, None, ""])
def test_invalid_dates_are_refused(team, bad):
    refused(AccessValidationError, "invalid_date", create, team, "user", "user", bad, "2030-06-20")
    refused(AccessValidationError, "invalid_date", create, team, "user", "user", "2030-06-20", bad)


def test_dates_as_text_are_accepted(team):
    entry, _ = create(team, "user", "user", "2030-06-20", "2030-06-21")
    assert (entry.starts_on, entry.ends_on) == (date(2030, 6, 20), date(2030, 6, 21))


def test_note_and_effect(team):
    entry, _ = create(team, "user", "user", note="n" * 500, effect="no_appointments")
    assert len(entry.note) == 500 and entry.effect == "no_appointments"
    refused(AccessValidationError, "note_too_long", create, team, "user", "user", note="n" * 501)
    refused(AccessValidationError, "invalid_request", create, team, "user", "user", note=None)
    for bad in ("vacation", "", None, 1):
        refused(AccessValidationError, "invalid_effect", create, team, "user", "user", effect=bad)


def test_overlapping_entries_are_allowed(team):
    create(team, "user", "user", TODAY + D, TODAY + 10 * D)
    create(team, "user", "user", TODAY + 5 * D, TODAY + 6 * D, effect="no_appointments")
    assert MemberTimeOff.objects.filter(membership=team["user"]).count() == 2


# --- "today" in the member's time zone -------------------------------------------------------------

LATE = datetime(2030, 6, 15, 23, 0, tzinfo=UTC)  # 16 June in Kiritimati (+14) and Tokyo (+9)


def test_today_is_the_members_local_date(team, monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: LATE)
    settings_for(team["user"], timezone="Pacific/Kiritimati")
    refused(AccessValidationError, "backdated", create, team, "user", "user", date(2030, 6, 15))
    create(team, "user", "user", date(2030, 6, 16))
    settings_for(team["user2"], timezone="Pacific/Honolulu")  # 13:00 on 15 June
    create(team, "user2", "user2", date(2030, 6, 15))


def test_without_a_member_zone_the_company_zone_decides(team, monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: LATE)
    Company.objects.filter(pk=team["c1"].pk).update(timezone="Asia/Tokyo")
    refused(AccessValidationError, "backdated", create, team, "user", "user", date(2030, 6, 15))


def test_a_zone_change_moves_an_entry_between_states(team, monkeypatch):
    monkeypatch.setattr(to, "_now", lambda: LATE)
    entry = time_off(team["user"], date(2030, 6, 16), date(2030, 6, 20))
    target = CompanyMembership.objects.select_related("company").get(pk=team["user"].pk)
    assert to.time_off_state(entry, to.member_today(target)) == "upcoming"  # UTC: still 15 June
    ws.update_availability_settings(Actor.api(team["user"]), team["c1"].pk, team["user"].pk,
                                    expected_version=ws.settings_version(target.pk, get_settings(target)),
                                    timezone="Pacific/Kiritimati")
    assert to.time_off_state(entry, to.member_today(target)) == "ongoing"
    refused(AccessValidationError, "time_off_not_editable", cancel, team, "user", entry)


@pytest.mark.parametrize("starts_on, ends_on, state", [
    (TODAY + D, TODAY + D, "upcoming"),
    (TODAY, TODAY, "ongoing"),  # both ends included
    (TODAY - 5 * D, TODAY, "ongoing"),
    (TODAY, TODAY + 5 * D, "ongoing"),
    (TODAY - 5 * D, TODAY - D, "past"),
])
def test_states_with_inclusive_dates(team, starts_on, ends_on, state):
    assert to.time_off_state(time_off(team["user"], starts_on, ends_on), TODAY) == state


def test_a_cancelled_entry_is_cancelled_whatever_its_dates(team):
    assert to.time_off_state(time_off(team["user"], TODAY - 5 * D, TODAY - D, cancelled=True), TODAY) == "cancelled"


# --- editing ---------------------------------------------------------------------------------------


def test_an_upcoming_entry_can_change_every_field(team):
    entry = time_off(team["user"], TODAY + 5 * D, TODAY + 6 * D)
    entry, result = edit(team, "user", entry, starts_on="2030-06-15", ends_on="2030-07-01",
                         effect="no_appointments", note="trip")
    assert result.changed
    assert (entry.starts_on, entry.ends_on, entry.effect, entry.note) == (TODAY, date(2030, 7, 1), "no_appointments", "trip")


@pytest.mark.parametrize("fields, code", [
    ({"starts_on": "2030-06-14"}, "backdated"),
    ({"ends_on": "2030-06-19"}, "dates_out_of_order"),
    ({"ends_on": "2031-06-21"}, "too_long"),
    ({"starts_on": "2032-06-16", "ends_on": "2032-06-16"}, "too_far_ahead"),
    ({"effect": "holiday"}, "invalid_effect"),
    ({"note": "n" * 501}, "note_too_long"),
    ({"starts_on": "tomorrow"}, "invalid_date"),
])
def test_an_upcoming_edit_follows_the_creation_rules(team, fields, code):
    entry = time_off(team["user"], TODAY + 5 * D, TODAY + 6 * D)
    refused(AccessValidationError, code, edit, team, "user", entry, **fields)
    assert not logs()


def test_an_ongoing_entry_can_change_its_end_and_note_only(team):
    entry = time_off(team["user"], TODAY - 2 * D, TODAY + 5 * D)
    entry, result = edit(team, "user", entry, ends_on="2030-06-30", note="longer")
    assert result.changed and (entry.ends_on, entry.note) == (date(2030, 6, 30), "longer")
    for fields in ({"starts_on": "2030-06-15"}, {"effect": "no_appointments"}):
        refused(AccessValidationError, "time_off_not_editable", edit, team, "user", entry, **fields)
    # the current values may be sent back unchanged
    assert not edit(team, "user", entry, starts_on="2030-06-13", effect="no_new_leads")[1].changed


def test_an_ongoing_entry_can_be_shortened_to_yesterday_which_ends_it(team):
    entry = time_off(team["user"], TODAY - 2 * D, TODAY + 5 * D)
    entry, _ = edit(team, "user", entry, ends_on="2030-06-14")
    assert entry.ends_on == TODAY - D and to.time_off_state(entry, TODAY) == "past"
    refused(AccessValidationError, "time_off_not_editable", edit, team, "user", entry, note="x")


def test_an_ongoing_entry_cannot_end_before_yesterday_or_its_start_or_run_too_long(team):
    entry = time_off(team["user"], TODAY - 2 * D, TODAY + 5 * D)
    refused(AccessValidationError, "backdated", edit, team, "user", entry, ends_on="2030-06-13")
    started_today = time_off(team["user"], TODAY, TODAY + 5 * D)
    refused(AccessValidationError, "dates_out_of_order", edit, team, "user", started_today, ends_on="2030-06-14")
    refused(AccessValidationError, "too_long", edit, team, "user", entry, ends_on="2031-06-14")  # 367 days
    assert edit(team, "user", entry, ends_on="2031-06-13")[1].changed  # 13 June 2030 to 13 June 2031: 366 days


def test_past_and_cancelled_entries_cannot_be_edited(team):
    past = time_off(team["user"], TODAY - 5 * D, TODAY - D)
    gone = time_off(team["user"], TODAY + 5 * D, cancelled=True)
    refused(AccessValidationError, "time_off_not_editable", edit, team, "user", past, note="x")
    refused(AccessValidationError, "time_off_cancelled", edit, team, "user", gone, note="x")


def test_nothing_changed_is_a_no_op(team):
    entry = time_off(team["user"], TODAY + 5 * D, note="same")
    stamp = entry.updated_at
    for fields in ({}, {"note": "same", "effect": "no_new_leads", "starts_on": "2030-06-20"}):
        assert not edit(team, "user", entry, **fields)[1].changed
    entry.refresh_from_db()
    assert entry.updated_at == stamp and not logs()


# --- cancelling ------------------------------------------------------------------------------------


def test_an_upcoming_entry_is_cancelled_softly(team):
    entry = time_off(team["user"], TODAY + D, TODAY + 3 * D)
    cancelled, result = cancel(team, "user", entry)
    assert cancelled.cancelled_at is not None and result.changed
    assert MemberTimeOff.objects.filter(pk=entry.pk).exists()


def test_only_upcoming_entries_can_be_cancelled(team):
    ongoing = time_off(team["user"], TODAY, TODAY + 3 * D)
    past = time_off(team["user"], TODAY - 3 * D, TODAY - D)
    refused(AccessValidationError, "time_off_not_editable", cancel, team, "user", ongoing)
    refused(AccessValidationError, "time_off_not_editable", cancel, team, "user", past)
    upcoming = time_off(team["user"], TODAY + D)
    cancel(team, "user", upcoming)
    refused(AccessValidationError, "time_off_cancelled", cancel, team, "user", upcoming)
    assert [e.kind for e in logs()] == ["time_off_cancelled"]


# --- versions --------------------------------------------------------------------------------------


def test_a_stale_version_is_refused_and_nothing_changes(team):
    entry = time_off(team["user"], TODAY + 5 * D)
    old = to.time_off_version(entry)
    edit(team, "user", entry, note="first")
    refused(AccessValidationError, "stale_version", edit, team, "user", entry, expected_version=old, note="second")
    refused(AccessValidationError, "stale_version", cancel, team, "user", entry, expected_version=old)
    entry.refresh_from_db()
    assert entry.note == "first" and entry.cancelled_at is None and len(logs()) == 1


def test_authorization_comes_before_the_version(team):
    entry = time_off(team["user2"], TODAY + 5 * D)
    refused(AccessDenied, "not_authorized", edit, team, "user", entry, expected_version="f" * 64, note="x")


def test_the_version_follows_the_entry_only(team):
    entry = time_off(team["user"], TODAY + 5 * D)
    seen = {to.time_off_version(entry)}
    for fields in ({"note": "a"}, {"effect": "no_appointments"}, {"ends_on": "2030-06-25"}, {"starts_on": "2030-06-19"}):
        edit(team, "user", entry, **fields)
        entry.refresh_from_db()
        seen.add(to.time_off_version(entry))
    current = to.time_off_version(entry)
    settings_for(team["user"], timezone="Asia/Karachi", use_own_hours=True)
    time_off(team["user"], TODAY + 20 * D)
    assert to.time_off_version(entry) == current
    cancel(team, "user", entry)
    entry.refresh_from_db()
    seen.add(to.time_off_version(entry))
    assert len(seen) == 6


@pytest.mark.parametrize("bad", [None, "", "x" * 64, "A" * 64])
def test_a_malformed_version_is_invalid(team, bad):
    entry = time_off(team["user"], TODAY + 5 * D)
    refused(AccessValidationError, "invalid_request", edit, team, "user", entry, expected_version=bad)
    refused(AccessValidationError, "invalid_request", cancel, team, "user", entry, expected_version=bad or "z")


# --- audit -----------------------------------------------------------------------------------------


def test_creating_editing_and_cancelling_write_one_row_each(team):
    entry, created = create(team, "avm", "user", TODAY + 5 * D, TODAY + 6 * D, note="trip")
    _, edited = edit(team, "avm", entry, ends_on="2030-06-22", note="longer trip")
    _, cancelled = cancel(team, "admin", entry)
    rows = [created.log_entries[0], edited.log_entries[0], cancelled.log_entries[0]]
    assert [r.kind for r in rows] == ["time_off_created", "time_off_edited", "time_off_cancelled"]
    assert (rows[0].old_value, rows[0].new_value) == (
        None, {"starts_on": "2030-06-20", "ends_on": "2030-06-21", "effect": "no_new_leads", "note": "trip"})
    assert (rows[1].old_value, rows[1].new_value) == (
        {"ends_on": "2030-06-21", "note": "trip"}, {"ends_on": "2030-06-22", "note": "longer trip"})
    entry.refresh_from_db()
    assert (rows[2].old_value, rows[2].new_value) == ({"cancelled_at": None}, {"cancelled_at": entry.cancelled_at.isoformat()})
    assert [(r.actor_id, r.source, r.operator_id) for r in rows] == [
        (team["avm"].pk, "api", None), (team["avm"].pk, "api", None), (team["admin"].pk, "api", None)]
    assert {(r.company_id, r.target_id, r.time_off_id) for r in rows} == {(team["c1"].pk, team["user"].pk, entry.pk)}
    assert len(logs()) == 3


def test_a_system_change_records_no_actor(team):
    _, result = create(team, SYSTEM, "user")
    row = result.log_entries[0]
    assert (row.source, row.actor_id, row.operator_id) == ("system", None, None)


@pytest.mark.parametrize("operation", ["create", "edit", "cancel"])
def test_a_failed_audit_insert_rolls_the_change_back(team, monkeypatch, operation):
    entry = time_off(team["user"], TODAY + 5 * D)
    before = list(MemberTimeOff.objects.values())

    def boom(*args, **kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(to, "_log_entry", boom)
    with pytest.raises(RuntimeError):
        {"create": lambda: create(team, "user", "user"), "edit": lambda: edit(team, "user", entry, note="x"),
         "cancel": lambda: cancel(team, "user", entry)}[operation]()
    assert list(MemberTimeOff.objects.values()) == before and not logs()


# --- availability_at --------------------------------------------------------------------------------

AT = datetime(2030, 6, 20, 12, 0, tzinfo=UTC)


def test_availability_at_follows_time_off_writes(team):
    entry, _ = create(team, "user", "user", date(2030, 6, 20), date(2030, 6, 20), effect="no_new_leads")
    at = availability_at(team["user"], AT)
    assert not at.accepts_new_leads and at.accepts_appointments and [s.id for s in at.applicable_time_off] == [entry.pk]
    edit(team, "user", entry, effect="no_appointments")
    at = availability_at(team["user"], AT)
    assert at.accepts_new_leads and not at.accepts_appointments
    cancel(team, "user", entry)
    at = availability_at(team["user"], AT)
    assert at.accepts_new_leads and at.accepts_appointments and at.applicable_time_off == ()


# --- Stage 11.3 removal stays independent ----------------------------------------------------------


def removal_version(member):
    member.refresh_from_db()
    return removal.removal_version(member, removal.holdings(member))


def test_time_off_does_not_change_removal_and_removal_keeps_it(team):
    before = removal_version(team["user"])
    entry, _ = create(team, "user", "user")
    edit(team, "user", entry, note="x")
    assert removal_version(team["user"]) == before
    removal.remove_member(Actor.api(team["admin"]), team["c1"].pk, team["user"].pk,
                          expected_version=removal_version(team["user"]))
    assert MemberTimeOff.objects.filter(pk=entry.pk, cancelled_at__isnull=True).exists()
    refused(AccessValidationError, "member_not_found", cancel, team, "admin", entry)
