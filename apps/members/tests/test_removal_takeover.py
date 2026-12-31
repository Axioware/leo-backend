"""
Stage 11.3, Phase 3: the removing Admin takes over the pending invitations the member sent.

    POST /api/v1/companies/{c}/members/{m}/removal/   {"expected_version": ..., "sent_invitations": "take_over"}

Each invitation goes through ``resend_invitation``, unchanged, inside the removal's transaction:
the Admin becomes the inviter, both links are replaced, the 48 hours restart, and the new emailed
link is sent after commit. All or nothing: a failure anywhere leaves every row as it was and
sends no email. Responses carry ids only, never a token or a link.
"""

import logging
import re
import smtplib
from datetime import timedelta

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission, Permission
from apps.access.services import change_access_level, set_membership_status
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.invitations import services as invitation_services
from apps.invitations import tokens
from apps.invitations.models import Invitation, InvitationJobRole
from apps.invitations.services import create_invitation, revoke_invitation
from apps.invitations.tests.helpers import emailed
from apps.members import removal
from apps.teams.models import TeamChangeLog
from apps.teams.services import create_team

from .test_removal_confirm import HEX, SYSTEM, confirm, outcome, snapshot, status_of, url, version

pytestmark = pytest.mark.django_db

PASSWORD = "Sufficiently-long-9x"
NOT_FOUND = "invitation_not_found"


# --- helpers -------------------------------------------------------------------------------------


def send(s, inviter, email, **kwargs):
    """An invitation and its copy token (InvitationResult), sent by ``inviter`` in company one."""
    return create_invitation(Actor.api(s[inviter]), s["c1"].pk, email, **kwargs)


def take_over(s, target, who="admin", expected=None):
    return confirm(s, target, {"expected_version": expected or version(s, target, who), "sent_invitations": "take_over"},
                   who=who)


def rows():
    """Every column a takeover could change, per invitation."""
    return {
        row[0]: row[1:]
        for row in Invitation.objects.values_list(
            "pk", "state", "invited_by_id", "token_digest", "email_token_digest", "expires_at",
            "email_sent_at", "revoked_by_id", "revoked_at", "access_level", "permissions", "email",
        )
    }


def full_snapshot():
    return {
        **snapshot(),
        "invitation_rows": rows(),
        "invitation_roles": set(InvitationJobRole.objects.values_list("invitation_id", "job_role_id")),
        "memberships": set(CompanyMembership.objects.values_list("pk", "status", "access_level")),
        "user_count": User.objects.count(),
    }


def mailed_token(message):
    return re.search(r"token=([A-Za-z0-9_-]+)", message.body).group(1)


def refused_code(call):
    with pytest.raises((AccessValidationError, AccessDenied)) as caught:
        call()
    return caught.value.code


@pytest.fixture
def three(svc):
    """
    ``admin2`` (the member to remove) sent three invitations, all different:
    a plain User one, a Read Only one with a stored permission and a job role, and an Admin one.
    """
    role = JobRole.objects.create(company=svc["c1"], name="Sales", slug="sales")
    sent = {
        "plain": send(svc, "admin2", "plain@example.com"),
        "rich": send(svc, "admin2", "rich@example.com", access_level="read_only", job_roles=[role],
                     permissions=[{"code": "leads.view", "effect": "deny", "value": ""}]),
        "admin": send(svc, "admin2", "boss@example.com", access_level="admin"),
    }
    svc["sent"] = sent
    svc["role"] = role
    svc["emailed"] = {name: emailed(result) for name, result in sent.items()}  # known emailed links
    svc["before"] = rows()
    mail.outbox.clear()
    return svc


# --- the takeover ------------------------------------------------------------------------------


def test_the_admin_takes_over_every_invitation_with_new_links_and_a_new_expiry(three, django_capture_on_commit_callbacks):
    s = three
    started = timezone.now()
    with django_capture_on_commit_callbacks() as callbacks:
        r = take_over(s, "admin2")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    ids = [s["sent"][n].invitation.pk for n in ("plain", "rich", "admin")]
    assert r.json() == {
        "id": str(s["admin2"].pk), "status": "removed", "teams_left": [],
        "invitations_revoked": [], "invitations_taken_over": [str(i) for i in ids], "handoff_defaults_cleared": [],
    }
    assert status_of(s["admin2"]) == "removed"
    after = rows()
    lifetime = timedelta(hours=48)
    for pk in ids:
        state, inviter, copy_digest, emailed_digest, expires, sent_at, revoked_by, revoked_at, level, perms, email = after[pk]
        old = s["before"][pk]
        assert state == "pending" and inviter == s["admin"].pk
        assert copy_digest != old[2] and emailed_digest not in (None, old[3])
        assert started + lifetime <= expires <= timezone.now() + lifetime
        assert sent_at is None and revoked_by is None and revoked_at is None
        assert (level, perms, email) == (old[8], old[9], old[10])  # what is offered is unchanged
    assert set(InvitationJobRole.objects.values_list("invitation_id", "job_role_id")) == {
        (s["sent"]["rich"].invitation.pk, s["role"].pk)
    }
    assert len(callbacks) == 3 and mail.outbox == []  # queued, sent only after commit


def test_the_new_emails_go_out_after_commit_from_the_admin(three, django_capture_on_commit_callbacks):
    s = three
    with django_capture_on_commit_callbacks() as callbacks:
        assert take_over(s, "admin2").status_code == 200
    assert mail.outbox == []
    for callback in callbacks:
        callback()
    assert sorted(m.to[0] for m in mail.outbox) == ["boss@example.com", "plain@example.com", "rich@example.com"]
    assert all("admin@example.com invited you" in m.body for m in mail.outbox)  # the new inviter
    assert all(rows()[s["sent"][n].invitation.pk][5] is not None for n in ("plain", "rich", "admin"))  # email_sent_at


def test_the_old_copy_and_emailed_links_stop_working(three):
    s = three
    assert take_over(s, "admin2").status_code == 200
    for name, result in s["sent"].items():
        for old in (result.token, s["emailed"][name]):
            assert refused_code(lambda: invitation_services.preview_invitation(old)) == NOT_FOUND
            assert refused_code(lambda: invitation_services.accept_invitation(old, password=PASSWORD)) == NOT_FOUND


def test_the_new_emailed_link_previews_and_accepts_as_the_admins_invitation(three, django_capture_on_commit_callbacks):
    s = three
    with django_capture_on_commit_callbacks(execute=True):
        assert take_over(s, "admin2").status_code == 200
    (message,) = [m for m in mail.outbox if m.to == ["rich@example.com"]]
    token = mailed_token(message)
    preview = invitation_services.preview_invitation(token)
    assert preview.next_step == "create_account" and preview.access_level == "read_only"
    membership = invitation_services.accept_invitation(token, password=PASSWORD)
    assert membership.status == "active" and membership.access_level == "read_only"
    assert MembershipPermission.objects.filter(membership=membership, permission__code="leads.view",
                                               effect="deny").exists()
    # Applied by the new inviter: the access audit names the removing Admin.
    assert AccessChangeLog.objects.filter(target=membership, kind="access_level", actor=s["admin"]).exists()
    assert Invitation.objects.get(pk=s["sent"]["rich"].invitation.pk).state == "accepted"


def test_a_legacy_invitation_without_an_emailed_link_gets_one(svc, django_capture_on_commit_callbacks):
    legacy = send(svc, "admin2", "legacy@example.com").invitation
    Invitation.objects.filter(pk=legacy.pk).update(email_token_digest=None)
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert take_over(svc, "admin2").json()["invitations_taken_over"] == [str(legacy.pk)]
    legacy.refresh_from_db()
    assert legacy.email_token_digest is not None and legacy.invited_by_id == svc["admin"].pk
    assert len(callbacks) == 1 and [m.to for m in mail.outbox] == [["legacy@example.com"]]
    assert invitation_services.preview_invitation(mailed_token(mail.outbox[0])).next_step == "create_account"


def test_a_disabled_target_account_is_removed_and_its_invitations_taken_over(svc):
    sent = send(svc, "admin2", "keep-going@example.com").invitation
    User.objects.filter(pk=svc["admin2"].user_id).update(is_active=False)
    r = take_over(svc, "admin2")
    assert r.status_code == 200 and r.json()["invitations_taken_over"] == [str(sent.pk)]
    assert Invitation.objects.get(pk=sent.pk).invited_by_id == svc["admin"].pk


# --- all or nothing ------------------------------------------------------------------------------


def test_a_failure_on_the_second_takeover_rolls_everything_back_and_sends_nothing(
    three, monkeypatch, django_capture_on_commit_callbacks
):
    s = three
    create_team(SYSTEM, s["c1"], "Alpha", [s["admin2"], s["ro"]])
    expected = version(s, "admin2")
    real = removal.resend_invitation
    calls = []

    def flaky(actor, company_id, invitation_id):
        calls.append(invitation_id)
        if len(calls) == 2:
            raise AccessValidationError("invitation_not_pending", "The invitation is not pending.")
        return real(actor, company_id, invitation_id)

    monkeypatch.setattr(removal, "resend_invitation", flaky)
    before = full_snapshot()
    with django_capture_on_commit_callbacks() as callbacks:
        r = take_over(s, "admin2", expected=expected)
    assert r.status_code == 400 and r.json()["code"] == "invitation_not_pending"
    assert calls[:2] == [s["sent"]["plain"].invitation.pk, s["sent"]["rich"].invitation.pk]
    assert full_snapshot() == before  # the first takeover, the removal, team links and audit: gone
    assert callbacks == [] and mail.outbox == []  # its queued email was discarded too
    assert invitation_services.preview_invitation(s["sent"]["plain"].token).email == "plain@example.com"


def test_an_invitation_with_a_retired_permission_fails_the_whole_removal(svc, django_capture_on_commit_callbacks):
    """T4: the Admin cannot re-send what they could not send today; nothing is revoked instead."""
    first = send(svc, "admin2", "first@example.com", access_level="read_only",
                 permissions=[{"code": "leads.view", "effect": "deny", "value": ""}])
    send(svc, "admin2", "second@example.com", permissions=[{"code": "leads.delete", "effect": "grant", "value": ""}])
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    expected = version(svc, "admin2")  # the catalog's retired flag is not part of the version
    before = full_snapshot()
    with django_capture_on_commit_callbacks() as callbacks:
        r = take_over(svc, "admin2", expected=expected)
    assert r.status_code == 400 and r.json()["code"] == "permission_retired"
    assert full_snapshot() == before  # the first one was taken over, then rolled back
    assert callbacks == [] and status_of(svc["admin2"]) == "active"
    assert not User.objects.filter(email__startswith="rehearsal-").exists()  # no ghost survives
    assert invitation_services.preview_invitation(first.token).email == "first@example.com"


def test_an_invitation_with_an_unknown_permission_fails_the_whole_removal(svc, django_capture_on_commit_callbacks):
    stray = send(svc, "admin2", "stray@example.com").invitation
    Invitation.objects.filter(pk=stray.pk).update(permissions=[{"code": "nope.missing", "effect": "grant", "value": ""}])
    before = full_snapshot()
    with django_capture_on_commit_callbacks() as callbacks:
        r = take_over(svc, "admin2")
    assert r.status_code == 400 and r.json()["code"] == "unknown_permission"
    assert full_snapshot() == before and callbacks == []


def test_a_stale_plan_takes_nothing_over_and_sends_nothing(three, monkeypatch, django_capture_on_commit_callbacks):
    s = three
    expected = version(s, "admin2")
    send(s, "admin2", "late@example.com")
    real, calls = removal.resend_invitation, []
    monkeypatch.setattr(removal, "resend_invitation", lambda *a: calls.append(a) or real(*a))
    before = full_snapshot()
    with django_capture_on_commit_callbacks() as callbacks:
        r = take_over(s, "admin2", expected=expected)
    assert outcome(r) == (409, "stale_removal_plan")
    assert full_snapshot() == before and callbacks == []
    assert calls == []  # compared first: a stale plan never reaches the takeover


def test_a_stale_plan_is_reported_as_stale_even_if_an_invitation_could_not_be_taken_over(svc):
    """The version is compared before any takeover, so the rehearsal's error never hides a stale plan."""
    send(svc, "admin2", "doomed@example.com", permissions=[{"code": "leads.delete", "effect": "grant", "value": ""}])
    expected = version(svc, "admin2")
    Permission.objects.filter(code="leads.delete").update(is_active=False)
    send(svc, "admin2", "late@example.com")
    assert outcome(take_over(svc, "admin2", expected=expected)) == (409, "stale_removal_plan")


# --- which invitations -------------------------------------------------------------------------


def test_an_invitation_expired_at_the_snapshot_is_left_exactly_as_it_was(svc):
    """O6 and rule 6: only invitations pending and unexpired under the lock are taken over."""
    live = send(svc, "admin2", "live@example.com").invitation
    expired = send(svc, "admin2", "expired@example.com").invitation
    Invitation.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(minutes=5))
    before = rows()[expired.pk]
    assert take_over(svc, "admin2").json()["invitations_taken_over"] == [str(live.pk)]
    assert rows()[expired.pk] == before  # still pending, still admin2's, same links and expiry


def test_an_invitation_expiring_after_the_preview_is_stale_not_renewed(svc, django_capture_on_commit_callbacks):
    i = send(svc, "admin2", "expiring@example.com").invitation
    expected = version(svc, "admin2")
    Invitation.objects.filter(pk=i.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    before = rows()[i.pk]
    with django_capture_on_commit_callbacks() as callbacks:
        assert outcome(take_over(svc, "admin2", expected=expected)) == (409, "stale_removal_plan")
    assert rows()[i.pk] == before and callbacks == []


def test_invitations_of_others_revoked_ones_and_other_companies_are_untouched(svc):
    mine = send(svc, "admin2", "mine@example.com").invitation
    theirs = send(svc, "admin", "theirs@example.com").invitation
    already = send(svc, "admin2", "already@example.com").invitation
    revoke_invitation(Actor.api(svc["admin"]), svc["c1"].pk, already.pk)
    admin_b = svc["member"](svc["c2"], "admin-b@example.com", "admin")
    far = create_invitation(Actor.api(admin_b), svc["c2"].pk, "far@example.com").invitation
    before = rows()
    assert take_over(svc, "admin2").json()["invitations_taken_over"] == [str(mine.pk)]
    after = rows()
    for untouched in (theirs, already, far):
        assert after[untouched.pk] == before[untouched.pk]


# --- refusals ------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["suspended", "demoted", "removed", "disabled", "suspended_system"])
def test_refusals_take_nothing_over_and_send_nothing(three, case, django_capture_on_commit_callbacks):
    s = three
    expected = removal.removal_version(s["admin2"], removal.holdings(s["admin2"]))
    change, code = {
        "suspended": (lambda: Company.objects.filter(pk=s["c1"].pk).update(status="suspended"), "company_suspended"),
        "suspended_system": (lambda: Company.objects.filter(pk=s["c1"].pk).update(status="suspended"),
                             "company_suspended"),
        "demoted": (lambda: change_access_level(SYSTEM, s["admin"], "user"), "not_authorized"),
        "removed": (lambda: set_membership_status(SYSTEM, s["admin"], "removed"), "actor_inactive"),
        "disabled": (lambda: User.objects.filter(pk=s["admin"].user_id).update(is_active=False), "actor_inactive"),
    }[case]
    change()
    actor = SYSTEM if case == "suspended_system" else Actor.api(s["admin"])
    before = full_snapshot()
    with django_capture_on_commit_callbacks() as callbacks:
        assert refused_code(lambda: removal.remove_member(
            actor, s["c1"].pk, s["admin2"].pk, expected_version=expected, sent_invitations="take_over",
        )) == code
    assert full_snapshot() == before and callbacks == []


def test_an_unknown_handover_is_refused_by_the_service_before_anything_is_read(svc):
    with CaptureQueriesContext(connection) as ctx:
        code = refused_code(lambda: removal.remove_member(
            Actor.api(svc["admin"]), svc["c1"].pk, svc["user"].pk, expected_version=HEX, sent_invitations="keep",
        ))
    assert code == "invalid_handover" and len(ctx.captured_queries) == 0


# --- audit and what is kept ----------------------------------------------------------------------


def test_one_access_entry_team_entries_and_no_trace_of_the_rehearsals(three):
    """D8/T7: the inviter change has no history row; the previous inviter is not kept anywhere."""
    s = three
    create_team(SYSTEM, s["c1"], "Alpha", [s["admin2"], s["ro"]])
    access, team, users = AccessChangeLog.objects.count(), TeamChangeLog.objects.count(), User.objects.count()
    memberships = CompanyMembership.objects.count()
    assert take_over(s, "admin2").status_code == 200
    assert AccessChangeLog.objects.count() == access + 1  # the status change only
    assert AccessChangeLog.objects.filter(target=s["admin2"], kind="status", new_value="removed").count() == 1
    assert TeamChangeLog.objects.count() == team + 1
    assert User.objects.count() == users and CompanyMembership.objects.count() == memberships
    assert not User.objects.filter(email__startswith="rehearsal-").exists()
    assert not Invitation.objects.filter(invited_by=s["admin2"]).exists()  # the old inviter is gone


def test_job_roles_overrides_and_accounts_are_kept(three):
    s = three
    before = snapshot()
    assert take_over(s, "admin2").status_code == 200
    after = snapshot()
    assert (after["job_roles"], after["overrides"], after["users"]) == (
        before["job_roles"], before["overrides"], before["users"]
    )


# --- email failure and secrets -------------------------------------------------------------------


def test_an_email_failure_after_commit_keeps_the_removal_and_logs_no_secret(
    three, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    s = three

    def broken(*args, **kwargs):
        raise smtplib.SMTPException("relay refused rich@example.com")

    monkeypatch.setattr(invitation_services, "send_mail", broken)
    with caplog.at_level(logging.DEBUG):
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            r = take_over(s, "admin2")
    assert r.status_code == 200 and len(callbacks) == 3
    assert status_of(s["admin2"]) == "removed"  # committed; the email is not part of the transaction
    errors = [rec for rec in caplog.records if rec.name == "apps.invitations" and rec.levelno == logging.ERROR]
    assert len(errors) == 3
    for rec in errors:
        text = rec.getMessage()
        assert "SMTPException" in text and "@" not in text and "token" not in text
    taken = [s["sent"][n].invitation.pk for n in ("plain", "rich", "admin")]
    assert all(rows()[pk][5] is None for pk in taken)  # email_sent_at stays empty
    assert all(rows()[pk][1] == s["admin"].pk for pk in taken)


def test_no_raw_token_in_the_response_the_database_or_the_logs(three, caplog, django_capture_on_commit_callbacks):
    s = three
    with caplog.at_level(logging.DEBUG):
        with django_capture_on_commit_callbacks(execute=True):
            r = take_over(s, "admin2")
    new = [mailed_token(m) for m in mail.outbox]
    old = [result.token for result in s["sent"].values()] + list(s["emailed"].values())
    assert len(new) == 3
    body = r.content.decode()
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    stored = repr(list(Invitation.objects.values()))
    for raw in new + old:
        assert raw not in body and raw not in logged and raw not in stored
    assert "token" not in body and "invite_url" not in body and "link" not in body
    # Only digests are stored: each new emailed link is found by its digest.
    assert {tokens.digest(t) for t in new} <= set(Invitation.objects.values_list("email_token_digest", flat=True))


# --- request and revoke -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("keep", ("sent_invitations must be revoke or take_over.", "invalid_handover")),
        ("", ("sent_invitations must be revoke or take_over.", "invalid_handover")),
        ("TAKE_OVER", ("sent_invitations must be revoke or take_over.", "invalid_handover")),
        (" take_over", ("sent_invitations must be revoke or take_over.", "invalid_handover")),
        (["take_over"], ("sent_invitations must be text.", "invalid_request")),
        (None, ("sent_invitations must be text.", "invalid_request")),
    ],
)
def test_only_revoke_and_take_over_are_accepted(three, value, expected):
    before = full_snapshot()
    r = confirm(three, "admin2", {"expected_version": HEX, "sent_invitations": value})
    assert r.status_code == 400 and r.json() == {"detail": expected[0], "code": expected[1]}
    assert full_snapshot() == before


def test_take_over_keeps_the_strict_json_rule(three):
    r = jwt_client(three["admin"].user).post(
        url(three["c1"], three["admin2"]), f"expected_version={HEX}&sent_invitations=take_over",
        content_type="application/x-www-form-urlencoded",
    )
    assert r.status_code == 415


def test_revoke_is_unchanged_and_sends_no_email(three, django_capture_on_commit_callbacks):
    s = three
    with django_capture_on_commit_callbacks() as callbacks:
        r = confirm(s, "admin2", {"expected_version": version(s, "admin2"), "sent_invitations": "revoke"})
    ids = [str(s["sent"][n].invitation.pk) for n in ("plain", "rich", "admin")]
    assert r.json()["invitations_revoked"] == ids and r.json()["invitations_taken_over"] == []
    assert set(Invitation.objects.filter(pk__in=ids).values_list("state", flat=True)) == {"revoked"}
    assert callbacks == []


def test_the_default_is_still_revoke(three):
    r = confirm(three, "admin2")
    assert r.json()["invitations_taken_over"] == [] and len(r.json()["invitations_revoked"]) == 3


# --- query counts --------------------------------------------------------------------------------


def _measure_take_over(s, target):
    body = {"expected_version": version(s, target), "sent_invitations": "take_over"}
    client = jwt_client(s["admin"].user)
    with CaptureQueriesContext(connection) as ctx:
        r = client.post(url(s["c1"], s[target]), body, format="json")
    measured = len(ctx.captured_queries)
    assert r.status_code == 200, r.content
    return measured


def test_the_query_count_is_fixed_plus_a_constant_per_invitation_of_each_kind(svc):
    """Plain User invitations skip the rehearsal; Read Only ones with a permission run it."""
    kinds = {
        "plain": {},
        "rehearsed": {"access_level": "read_only", "permissions": [{"code": "leads.view", "effect": "deny", "value": ""}]},
    }
    counts = {}
    for kind, extra in kinds.items():
        for n in (0, 2, 4):
            name = f"{kind}_{n}"
            svc[name] = svc["member"](svc["c1"], f"{name}@example.com", "admin")
            for k in range(n):
                send(svc, name, f"{name}-guest{k}@example.com", **extra)
            counts[kind, n] = _measure_take_over(svc, name)
    per = {}
    for kind in kinds:
        per[kind] = (counts[kind, 4] - counts[kind, 2]) // 2
        assert counts[kind, 4] - counts[kind, 2] == 2 * per[kind]  # linear
        assert counts[kind, 2] - counts[kind, 0] == 2 * per[kind] + 1  # plus the invitations' roles, read once
    # Measured on SQLite: 22 with no invitation (D2.2c-3 H5: +1, the hand-off defaults read), +7 per
    # plain one, +40 per rehearsed one (the rehearsal creates and rolls back a throwaway account,
    # membership and access changes).
    assert counts["plain", 0] <= 22
    assert per["plain"] <= PLAIN and per["rehearsed"] <= REHEARSED


PLAIN = 7  # measured on SQLite
REHEARSED = 40  # measured on SQLite


# --- OpenAPI -------------------------------------------------------------------------------------


def test_take_over_is_documented(svc):
    schema = SchemaGenerator().get_schema(request=None, public=True)
    components = schema["components"]["schemas"]
    choice = components["RemovalRequest"]["properties"]["sent_invitations"]
    ref = choice["allOf"][0]["$ref"] if "allOf" in choice else choice["$ref"]
    assert components[ref.rsplit("/", 1)[1]]["enum"] == ["revoke", "take_over"]
    result = components["RemovalResult"]
    taken = result["properties"]["invitations_taken_over"]
    assert taken["type"] == "array" and taken["items"]["format"] == "uuid"
    assert set(result["required"]) >= {"id", "status", "teams_left", "invitations_revoked", "invitations_taken_over"}
