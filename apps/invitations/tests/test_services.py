import hashlib
import json
import re
from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from apps.access import registry, resolver
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import AccessChangeLog, MembershipPermission
from apps.access.services import (
    OverrideSpec,
    change_access_level,
    clear_permission_override,
    set_membership_status,
    set_permission_override,
)
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole, User
from apps.invitations import services
from apps.invitations.models import Invitation

from .helpers import api, emailed, invite, refused

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
PENDING = Invitation.State.PENDING


@pytest.fixture
def sent(django_capture_on_commit_callbacks):
    """``with sent():`` runs the after-commit email, as a real request would."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


def counts():
    return (
        User.objects.count(), CompanyMembership.objects.count(), AccessChangeLog.objects.count(),
        Invitation.objects.count(),
    )


def spec(code, effect="grant", value=""):
    return {"code": code, "effect": effect, "value": value}


# --- creating: who may, and what is stored -------------------------------------------


def test_an_admin_invites_with_one_secret_link(ivt):
    result = invite(ivt, "admin", "  New.Person@Example.COM ")
    invitation = result.invitation
    assert invitation.email == "new.person@example.com"
    assert (invitation.state, invitation.access_level, invitation.invited_by_id) == (
        "pending", "user", ivt["admin"].pk,
    )
    assert abs(invitation.expires_at - (timezone.now() + timedelta(hours=48))) < timedelta(seconds=30)
    assert result.token and result.token in result.link
    assert "token=" in result.link


def test_only_a_digest_of_the_token_is_stored(ivt):
    result = invite(ivt)
    invitation = Invitation.objects.get(pk=result.invitation.pk)
    assert invitation.token_digest == hashlib.sha256(result.token.encode()).hexdigest()
    assert invitation.token_digest != result.token
    everything = json.dumps(
        list(Invitation.objects.values()), default=str
    ) + json.dumps(list(AccessChangeLog.objects.values()), default=str)
    assert result.token not in everything
    assert "token" not in repr(result)  # the raw token is not even in the repr
    assert len(invitation.token_digest) == 64


def test_tokens_are_unique_and_long(ivt):
    a, b = invite(ivt, email="a@example.com"), invite(ivt, email="b@example.com")
    assert a.token != b.token and len(a.token) >= 40


@pytest.mark.parametrize("who", ["admin", "inviter", "mgr"])
def test_members_with_the_invites_permission_may_invite(ivt, who):
    assert invite(ivt, who).invitation.invited_by_id == ivt[who].pk


@pytest.mark.parametrize("who", ["user", "ro", "manager"])
def test_members_without_it_may_not(ivt, who):
    before = counts()
    assert refused(lambda: invite(ivt, who), AccessDenied) == "not_authorized"
    assert counts() == before


def test_a_read_only_member_cannot_hold_it_even_when_granted(ivt):
    MembershipPermission.objects.create(  # stored directly: the services refuse this grant
        membership=ivt["ro"], permission=ivt["catalog"]["team.invites"], effect="grant"
    )
    assert refused(lambda: invite(ivt, "ro"), AccessDenied) == "not_authorized"


@pytest.mark.parametrize("state", ["pending", "removed"])
def test_an_inactive_member_cannot_invite(ivt, state):
    CompanyMembership.objects.filter(pk=ivt["inviter"].pk).update(status=state)
    assert refused(lambda: invite(ivt, "inviter"), AccessDenied) == "actor_inactive"


def test_a_deactivated_account_cannot_invite(ivt):
    User.objects.filter(pk=ivt["inviter"].user_id).update(is_active=False)
    assert refused(lambda: invite(ivt, "inviter"), AccessDenied) == "actor_inactive"


def test_another_companys_admin_cannot_invite_into_this_company(ivt):
    call = lambda: services.create_invitation(
        Actor.api(ivt["other_admin"]), ivt["c1"].pk, "x@example.com"
    )
    assert refused(call, AccessDenied) == "cross_company"
    assert not Invitation.objects.exists()


@pytest.mark.parametrize("actor", [Actor.system()])
def test_only_members_send_invitations(ivt, actor):
    assert refused(
        lambda: services.create_invitation(actor, ivt["c1"].pk, "x@example.com"), AccessDenied
    ) == "not_authorized"


def test_a_suspended_company_cannot_invite(ivt):
    ivt["c1"].status = "suspended"
    ivt["c1"].save()
    assert refused(lambda: invite(ivt), AccessDenied) == "company_suspended"


def test_an_unknown_company(ivt):
    import uuid

    call = lambda: services.create_invitation(api(ivt, "admin"), uuid.uuid4(), "x@example.com")
    assert refused(call, AccessValidationError) == "company_not_found"


@pytest.mark.parametrize("email", ["", "nope", "a@", "@b.com", None, 7])
def test_a_bad_email_is_refused(ivt, email):
    assert refused(lambda: invite(ivt, email=email), AccessValidationError) == "invalid_email"


# --- access level, job roles, permissions: the access services decide ------------------


def test_the_selection_is_saved_with_the_invitation(ivt):
    result = invite(
        ivt, "admin", access_level="read_only", job_roles=[ivt["sales"], ivt["ops"].pk],
        permissions=[spec("leads.view", "deny")],
    )
    stored = Invitation.objects.get(pk=result.invitation.pk)
    assert stored.access_level == "read_only"
    assert stored.permissions == [{"code": "leads.view", "effect": "deny", "value": ""}]
    assert set(stored.job_roles.values_list("slug", flat=True)) == {"sales", "operations"}
    # Nothing is applied yet.
    assert not CompanyMembership.objects.filter(user__email=stored.email).exists()


def test_the_creation_leaves_no_trace_of_the_rehearsal(ivt):
    before = counts()
    invite(ivt, "admin", access_level="read_only", permissions=[spec("leads.view", "deny")])
    users, members, log, invitations = counts()
    assert (users, members, log) == before[:3] and invitations == before[3] + 1
    assert not User.objects.filter(email__endswith="@invitations.invalid").exists()


def test_a_refused_creation_leaves_no_trace_either(ivt):
    before = counts()
    call = lambda: invite(ivt, "mgr", permissions=[spec("team.teams")])
    assert refused(call, AccessDenied) == "only_admin_grants"
    assert counts() == before


def test_a_manager_cannot_hand_out_read_only_because_it_sees_more_leads(ivt):
    assert refused(lambda: invite(ivt, "mgr", access_level="read_only"), AccessDenied) == "exceeds_grant_ceiling"
    assert invite(ivt, "admin", access_level="read_only")


def test_only_an_admin_invites_an_admin(ivt):
    assert refused(lambda: invite(ivt, "mgr", access_level="admin"), AccessDenied) in (
        "only_admin_creates_admin", "only_admin_manages_admin", "not_authorized"
    )
    assert refused(lambda: invite(ivt, "inviter", access_level="admin"), AccessDenied) == "not_authorized"
    assert invite(ivt, "admin", access_level="admin").invitation.access_level == "admin"


def test_an_inviter_without_manage_access_cannot_choose_anything_but_the_default(ivt):
    assert invite(ivt, "inviter", email="default@example.com").invitation.access_level == "user"
    for kwargs in ({"access_level": "read_only"}, {"permissions": [spec("leads.view", "deny")]}):
        assert refused(lambda: invite(ivt, "inviter", **kwargs), AccessDenied) == "not_authorized"


def test_the_grant_ceiling_applies_to_invitations(ivt):
    call = lambda: invite(ivt, "mgr", permissions=[spec("seller_contacts.export")])
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"  # the manager does not hold it
    ok = invite(ivt, "mgr", permissions=[spec("leads.delete")])  # the manager holds it
    assert ok.invitation.permissions[0]["code"] == "leads.delete"
    assert invite(ivt, "admin", email="b@example.com", permissions=[spec("team.teams")])  # an Admin may


def test_choice_permissions_are_compared_by_rank(ivt):
    set_permission_override(SYSTEM, ivt["mgr"], OverrideSpec("reports.level", "grant", "overview"))
    assert invite(ivt, "mgr", permissions=[spec("reports.level", "grant", "overview")])
    call = lambda: invite(
        ivt, "mgr", email="b@example.com", permissions=[spec("reports.level", "grant", "detailed")]
    )
    assert refused(call, AccessDenied) == "exceeds_grant_ceiling"


@pytest.mark.parametrize(
    "kwargs, code",
    [
        ({"access_level": "root"}, "invalid_access_level"),
        ({"permissions": [spec("no.such.code")]}, "unknown_permission"),
        ({"permissions": [spec("leads.view", "maybe")]}, "invalid_permissions"),
        ({"permissions": [spec("leads.view"), spec("leads.view", "deny")]}, "invalid_permissions"),
        ({"permissions": ["leads.view"]}, "invalid_permissions"),
        ({"access_level": "read_only", "permissions": [spec("leads.delete")]}, "read_only_clamp"),
        ({"access_level": "admin", "permissions": [spec("leads.delete")]}, "admin_overrides_not_allowed"),
    ],
)
def test_invalid_selections_are_refused_with_the_access_services_own_codes(ivt, kwargs, code):
    before = counts()
    assert refused(lambda: invite(ivt, "admin", **kwargs)) == code
    assert counts() == before


def test_job_roles_must_belong_to_this_company_and_be_active(ivt):
    for roles in ([ivt["other_role"]], [ivt["sales"], ivt["other_role"].pk], ["not-a-uuid"]):
        assert refused(lambda: invite(ivt, job_roles=roles), AccessValidationError) == "job_role_not_found"
    JobRole.objects.filter(pk=ivt["ops"].pk).update(is_active=False)
    assert refused(lambda: invite(ivt, job_roles=[ivt["ops"]]), AccessValidationError) == "job_role_not_found"
    assert not Invitation.objects.exists()


def test_repeated_job_roles_count_once(ivt):
    result = invite(ivt, job_roles=[ivt["sales"], ivt["sales"].pk])
    assert result.invitation.job_role_links.count() == 1


# --- duplicates ----------------------------------------------------------------------------


def test_one_pending_invitation_per_email_whatever_the_case(ivt):
    invite(ivt, email="dup@example.com")
    for email in ("dup@example.com", "DUP@example.com", " dup@Example.com "):
        assert refused(lambda: invite(ivt, "mgr", email=email), AccessValidationError) == "duplicate_invitation"
    assert Invitation.objects.filter(email="dup@example.com").count() == 1


def test_the_same_email_may_be_invited_by_another_company(ivt):
    invite(ivt, email="both@example.com")
    result = services.create_invitation(
        Actor.api(ivt["other_admin"]), ivt["c2"].pk, "both@example.com"
    )
    assert result.invitation.company_id == ivt["c2"].pk


def test_a_revoked_or_expired_invitation_does_not_block_a_new_one(ivt):
    first = invite(ivt, email="again@example.com")
    services.revoke_invitation(api(ivt, "admin"), ivt["c1"].pk, first.invitation.pk)
    second = invite(ivt, email="again@example.com")
    Invitation.objects.filter(pk=second.invitation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    third = invite(ivt, email="again@example.com")
    assert Invitation.objects.get(pk=second.invitation.pk).state == "expired"
    assert third.invitation.state == "pending"
    assert Invitation.objects.filter(email="again@example.com", state="pending").count() == 1


@pytest.mark.parametrize("status", ["active", "pending", "removed"])
def test_an_existing_member_is_not_invited(ivt, status):
    CompanyMembership.objects.filter(pk=ivt["user"].pk).update(status=status)
    assert refused(
        lambda: invite(ivt, email="user@example.com"), AccessValidationError
    ) == "already_member"


def test_an_account_in_another_company_may_be_invited(ivt):
    assert invite(ivt, email="other@example.com").invitation.state == "pending"


# --- email ------------------------------------------------------------------------------------


def mailed_token(message):
    return re.search(r"token=([A-Za-z0-9_-]+)", message.body).group(1)


def test_the_link_is_emailed_automatically(ivt, sent):
    with sent():
        result = invite(ivt, "admin", "invitee@example.com")
    (message,) = mail.outbox
    assert message.to == ["invitee@example.com"]
    assert ivt["c1"].name in message.subject
    assert "48 hours" in message.body
    # the email carries its own link, not the copy link the inviter was given
    assert result.link not in message.body and result.token not in message.body
    stored = Invitation.objects.get(pk=result.invitation.pk)
    assert stored.email_sent_at is not None
    token = mailed_token(message)
    assert stored.email_token_digest == hashlib.sha256(token.encode()).hexdigest()
    assert services.preview_invitation(token).next_step == "create_account"


def test_no_email_goes_out_when_the_creation_fails(ivt, sent):
    with sent():
        refused(lambda: invite(ivt, "mgr", permissions=[spec("team.teams")]))
    assert mail.outbox == []


def test_a_mail_failure_does_not_lose_the_invitation_or_leak_the_token(ivt, sent, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise OSError("smtp down")

    monkeypatch.setattr(services, "send_mail", boom)
    with caplog.at_level("ERROR"), sent():
        result = invite(ivt, email="x@example.com")
    stored = Invitation.objects.get(pk=result.invitation.pk)
    assert stored.state == "pending" and stored.email_sent_at is None  # the inviter can copy the link
    assert result.token not in caplog.text and "x@example.com" not in caplog.text
    assert stored.token_digest not in caplog.text
    assert stored.email_token_digest not in caplog.text


# --- resend and revoke -------------------------------------------------------------------------


def test_resend_gives_a_new_link_and_kills_the_old_one(ivt, sent):
    with sent():
        old = invite(ivt, email="r@example.com")
    Invitation.objects.filter(pk=old.invitation.pk).update(expires_at=timezone.now() + timedelta(hours=1))
    with sent():
        new = services.resend_invitation(api(ivt, "inviter"), ivt["c1"].pk, old.invitation.pk)
    assert new.token != old.token
    assert abs(new.invitation.expires_at - (timezone.now() + timedelta(hours=48))) < timedelta(seconds=30)
    assert refused(lambda: services.preview_invitation(old.token)) == "invitation_not_found"
    assert services.preview_invitation(new.token).email == "r@example.com"
    assert len(mail.outbox) == 2
    old_mailed, new_mailed = mailed_token(mail.outbox[0]), mailed_token(mail.outbox[1])
    assert new_mailed != old_mailed and new.token not in mail.outbox[1].body
    assert refused(lambda: services.preview_invitation(old_mailed)) == "invitation_not_found"
    assert services.preview_invitation(new_mailed).next_step == "create_account"


@pytest.mark.parametrize("how", ["expired", "revoked"])
def test_only_a_pending_invitation_is_resent_or_revoked(ivt, how):
    result = invite(ivt)
    extra = {"revoked_at": timezone.now(), "revoked_by": ivt["admin"]} if how == "revoked" else {}
    Invitation.objects.filter(pk=result.invitation.pk).update(state=how, **extra)
    for call in (services.resend_invitation, services.revoke_invitation):
        assert refused(
            lambda: call(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk), AccessValidationError
        ) == "invitation_not_pending"


def test_revoking_ends_the_link(ivt):
    result = invite(ivt)
    revoked = services.revoke_invitation(api(ivt, "mgr"), ivt["c1"].pk, result.invitation.pk)
    assert (revoked.state, revoked.revoked_by_id) == ("revoked", ivt["mgr"].pk)
    assert refused(lambda: services.preview_invitation(result.token)) == "invitation_revoked"
    assert refused(lambda: services.accept_invitation(result.token, password="Sufficiently-long-9")) == "invitation_revoked"


def test_resend_and_revoke_need_the_permission_and_the_right_company(ivt):
    result = invite(ivt)
    for call in (services.resend_invitation, services.revoke_invitation):
        assert refused(
            lambda: call(api(ivt, "user"), ivt["c1"].pk, result.invitation.pk), AccessDenied
        ) == "not_authorized"
        # Another company's admin, naming either company: nothing is revealed or changed.
        assert refused(
            lambda: call(Actor.api(ivt["other_admin"]), ivt["c2"].pk, result.invitation.pk)
        ) == "invitation_not_found"
        assert refused(
            lambda: call(Actor.api(ivt["other_admin"]), ivt["c1"].pk, result.invitation.pk), AccessDenied
        ) == "cross_company"
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"


def test_the_pending_list_holds_only_outstanding_invitations_of_the_company(ivt):
    keep = invite(ivt, email="keep@example.com").invitation
    gone = invite(ivt, email="gone@example.com").invitation
    old = invite(ivt, email="old@example.com").invitation
    services.revoke_invitation(api(ivt, "admin"), ivt["c1"].pk, gone.pk)
    Invitation.objects.filter(pk=old.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    services.create_invitation(Actor.api(ivt["other_admin"]), ivt["c2"].pk, "elsewhere@example.com")
    assert list(services.pending_invitations(ivt["c1"].pk)) == [keep]


# --- resend takes over the invitation (the resender's authority is judged) ---------------------


def test_a_lesser_manager_cannot_resend_an_admin_invitation(ivt):
    result = invite(ivt, "admin", "boss@example.com", access_level="admin")
    before = Invitation.objects.values().get(pk=result.invitation.pk)
    code = refused(
        lambda: services.resend_invitation(api(ivt, "mgr"), ivt["c1"].pk, result.invitation.pk),
        AccessDenied,
    )
    assert code  # the access services' own refusal (Admin level is Admin-only)
    assert Invitation.objects.values().get(pk=result.invitation.pk) == before
    assert services.preview_invitation(result.token).email == "boss@example.com"  # old link intact


def test_a_member_who_could_not_grant_the_permissions_cannot_resend(ivt):
    result = invite(
        ivt, "admin", "p@example.com", permissions=[spec("leads.delete")]
    )
    before = Invitation.objects.values().get(pk=result.invitation.pk)
    # `inviter` only holds team.invites: no authority over other permissions.
    assert refused(lambda: services.resend_invitation(api(ivt, "inviter"), ivt["c1"].pk, result.invitation.pk))
    assert Invitation.objects.values().get(pk=result.invitation.pk) == before


def test_an_authorized_resender_becomes_the_responsible_inviter(ivt, sent):
    result = invite(ivt, "admin", "m@example.com", permissions=[spec("leads.delete")])
    with sent():
        new = services.resend_invitation(api(ivt, "mgr"), ivt["c1"].pk, result.invitation.pk)
    stored = Invitation.objects.get(pk=result.invitation.pk)
    assert stored.invited_by_id == ivt["mgr"].pk
    assert refused(lambda: services.preview_invitation(result.token)) == "invitation_not_found"
    assert stored.token_digest == hashlib.sha256(new.token.encode()).hexdigest()


def test_an_invitation_is_recovered_when_its_inviter_lost_authority(ivt):
    result = invite(ivt, "mgr", "rec@example.com", permissions=[spec("leads.delete")])
    set_membership_status(SYSTEM, ivt["mgr"], "removed")
    old_mailed = emailed(result)
    assert refused(
        lambda: services.accept_invitation(old_mailed, password="Sufficiently-long-9"),
        AccessValidationError,
    ) == "inviter_not_authorized"
    new = services.resend_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    assert Invitation.objects.get(pk=result.invitation.pk).invited_by_id == ivt["admin"].pk
    for dead in (result.token, old_mailed):  # both old links are dead
        assert refused(
            lambda: services.accept_invitation(dead, password="Sufficiently-long-9"),
            AccessValidationError,
        ) == "invitation_not_found"
    membership = services.accept_invitation(emailed(new), password="Sufficiently-long-9")
    assert membership.status == "active"
    assert resolver.has_perm(membership, "leads.delete")


def test_the_new_responsible_inviter_is_checked_at_acceptance(ivt):
    result = invite(ivt, "admin", "chk@example.com", permissions=[spec("leads.delete")])
    new = services.resend_invitation(api(ivt, "mgr"), ivt["c1"].pk, result.invitation.pk)
    set_membership_status(SYSTEM, ivt["mgr"], "removed")  # the resender, not the original, counts
    assert refused(
        lambda: services.accept_invitation(emailed(new), password="Sufficiently-long-9"),
        AccessValidationError,
    ) == "inviter_not_authorized"


def test_the_mail_failure_log_has_no_traceback_or_address(ivt, sent, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise OSError("refused recipient x@example.com")

    monkeypatch.setattr(services, "send_mail", boom)
    with caplog.at_level("ERROR"), sent():
        invite(ivt, email="x@example.com")
    assert "OSError" in caplog.text
    assert "x@example.com" not in caplog.text and all(r.exc_info is None for r in caplog.records)


# --- review follow-ups: preview consistency, updated_at -----------------------------------------


def test_a_preview_reads_the_invitation_in_one_statement(ivt):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    result = invite(ivt, email="pv@example.com")
    with CaptureQueriesContext(connection) as queries:
        assert services.preview_invitation(result.token).email == "pv@example.com"
    # one read of the invitation (company joined in); the other is the account lookup
    assert sum('"invitations_invitation"' in q["sql"] for q in queries) == 1
    assert not any("FOR UPDATE" in q["sql"] for q in queries)
    new = services.resend_invitation(api(ivt, "admin"), ivt["c1"].pk, result.invitation.pk)
    assert refused(lambda: services.preview_invitation(result.token)) == "invitation_not_found"
    assert services.preview_invitation(new.token).email == "pv@example.com"


def test_lazy_expiry_moves_updated_at(ivt):
    result = invite(ivt, email="ex@example.com")
    old = timezone.now() - timedelta(days=3)
    Invitation.objects.filter(pk=result.invitation.pk).update(
        expires_at=timezone.now() - timedelta(hours=1), updated_at=old
    )
    invite(ivt, email="ex@example.com")  # a new invitation lazily expires the stale one
    stale = Invitation.objects.get(pk=result.invitation.pk)
    assert stale.state == "expired" and stale.updated_at > old + timedelta(days=2)


def test_recording_the_email_moves_updated_at(ivt, sent):
    result = invite(ivt, email="up@example.com")
    old = timezone.now() - timedelta(days=3)
    Invitation.objects.filter(pk=result.invitation.pk).update(updated_at=old)
    with sent():
        services._send_email(result.invitation.pk, result.token)
    stored = Invitation.objects.get(pk=result.invitation.pk)
    assert stored.email_sent_at is not None and stored.updated_at > old + timedelta(days=2)
