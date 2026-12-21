from datetime import timedelta

import pytest
from django.utils import timezone

from apps.access import resolver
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
from apps.access import services as access_services
from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole, User
from apps.invitations import services
from apps.invitations.models import Invitation

from .helpers import api, emailed, invite, refused

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
PASSWORD = "Sufficiently-long-9x"


def spec(code, effect="grant", value=""):
    return {"code": code, "effect": effect, "value": value}


def accept_new(result, **kwargs):
    """A brand-new account accepts, through the EMAILED link (the copy link cannot create one)."""
    kwargs.setdefault("password", PASSWORD)
    return services.accept_invitation(emailed(result), **kwargs)


def state_of(ivt):
    return (
        User.objects.count(), CompanyMembership.objects.count(), AccessChangeLog.objects.count(),
        MembershipJobRole.objects.count(), MembershipPermission.objects.count(),
    )


# --- looking at an invitation ----------------------------------------------------------------


def test_a_preview_shows_what_the_invitee_needs(ivt):
    result = invite(ivt, email="p@example.com", access_level="read_only")
    preview = services.preview_invitation(result.token)
    assert (preview.company_name, preview.email, preview.access_level, preview.user_exists) == (
        "Alpha", "p@example.com", "read_only", False,
    )
    other = invite(ivt, email="other@example.com")  # an account that exists (company two's member)
    assert services.preview_invitation(other.token).user_exists is True


@pytest.mark.parametrize("token", ["", "x", "a" * 43, "a" * 5000, None, 5, "é" * 43, " "])
def test_an_invalid_token_is_not_found(ivt, token):
    assert refused(lambda: services.preview_invitation(token), AccessValidationError) == "invitation_not_found"
    assert refused(lambda: services.accept_invitation(token, password=PASSWORD), AccessValidationError) == "invitation_not_found"
    assert not User.objects.filter(email__startswith="x").exists()


def test_a_token_is_only_good_for_its_own_invitation(ivt):
    a, b = invite(ivt, email="a@example.com"), invite(ivt, email="b@example.com")
    assert services.preview_invitation(a.token).email == "a@example.com"
    assert services.preview_invitation(b.token).email == "b@example.com"


def test_an_expired_invitation_is_refused_at_the_boundary(ivt):
    result = invite(ivt)
    pk = result.invitation.pk
    Invitation.objects.filter(pk=pk).update(expires_at=timezone.now() + timedelta(seconds=30))
    assert services.preview_invitation(result.token)
    Invitation.objects.filter(pk=pk).update(expires_at=timezone.now())
    assert refused(lambda: accept_new(result), AccessValidationError) == "invitation_expired"
    assert refused(lambda: services.preview_invitation(result.token)) == "invitation_expired"
    assert not User.objects.filter(email="newbie@example.com").exists()
    assert Invitation.objects.get(pk=pk).state == "pending"  # untouched by a refusal


# --- a new user ---------------------------------------------------------------------------------


def test_a_new_user_accepts_and_gets_what_was_selected(ivt):
    result = invite(
        ivt, "mgr", "fresh@example.com", access_level="user",
        job_roles=[ivt["sales"], ivt["ops"]], permissions=[spec("leads.delete"), spec("leads.view", "deny")],
    )
    membership = accept_new(result, first_name="Fay", last_name="Fresh")

    user = User.objects.get(email="fresh@example.com")
    assert user.check_password(PASSWORD) and user.password != PASSWORD
    assert (user.first_name, user.last_name, user.is_active, user.is_staff) == ("Fay", "Fresh", True, False)
    assert (membership.company_id, membership.user_id, membership.status, membership.access_level) == (
        ivt["c1"].pk, user.pk, "active", "user",
    )
    assert membership.joined_at is not None
    assert set(membership.job_roles.values_list("slug", flat=True)) == {"sales", "operations"}
    assert set(MembershipPermission.objects.filter(membership=membership).values_list(
        "permission__code", "effect")) == {("leads.delete", "grant"), ("leads.view", "deny")}
    assert resolver.has_perm(membership, "leads.delete") and not resolver.has_perm(membership, "leads.view")
    invitation = Invitation.objects.get(pk=result.invitation.pk)
    assert (invitation.state, invitation.membership_id) == ("accepted", membership.pk)
    assert invitation.accepted_at is not None


@pytest.mark.parametrize("level", ["read_only", "admin", "user"])
def test_the_access_level_is_applied(ivt, level):
    membership = accept_new(invite(ivt, "admin", access_level=level))
    assert membership.access_level == level and membership.status == "active"


def test_the_audit_log_shows_who_set_what(ivt):
    result = invite(ivt, "admin", access_level="read_only", permissions=[spec("leads.view", "deny")])
    membership = accept_new(result)
    log = list(AccessChangeLog.objects.filter(target=membership).order_by("sequence"))
    assert [(e.sequence, e.kind) for e in log] == [
        (1, "created"), (2, "access_level"), (3, "deny"), (4, "status"),
    ]
    created, level, deny, status = log
    assert (created.source, created.new_value) == ("system", "user")  # the starting point
    assert (level.source, level.actor_id, deny.actor_id) == ("api", ivt["admin"].pk, ivt["admin"].pk)
    assert (status.source, status.new_value) == ("system", "active")


def test_the_password_is_validated_and_required(ivt):
    result = invite(ivt)
    token = emailed(result)
    for password, code in (("", "password_required"), ("short", "invalid_password"),
                           ("password", "invalid_password"), ("12345678901", "invalid_password"),
                           ("newbie@example.com", "invalid_password")):
        before = state_of(ivt)
        assert refused(lambda: services.accept_invitation(token, password=password)) == code
        assert state_of(ivt) == before
    assert accept_new(result)


# --- an existing user ---------------------------------------------------------------------------


def test_an_existing_user_accepts_while_signed_in(ivt):
    user = ivt["other"].user  # has an account, member of company two only
    result = invite(ivt, "admin", user.email, job_roles=[ivt["sales"]], access_level="read_only")
    membership = services.accept_invitation(result.token, user=user)
    assert (membership.user_id, membership.company_id, membership.status) == (user.pk, ivt["c1"].pk, "active")
    assert membership.access_level == "read_only"
    assert User.objects.filter(email=user.email).count() == 1
    assert CompanyMembership.objects.filter(user=user).count() == 2  # company two untouched
    user.refresh_from_db()
    assert user.check_password("pw-12345!x")


def test_an_existing_account_must_sign_in(ivt):
    result = invite(ivt, email=ivt["other"].user.email)
    before = state_of(ivt)
    assert refused(lambda: services.accept_invitation(result.token, password=PASSWORD), AccessDenied) == "login_required"
    assert state_of(ivt) == before
    ivt["other"].user.refresh_from_db()
    assert not ivt["other"].user.check_password(PASSWORD)  # cannot be taken over by a link


def test_the_signed_in_email_must_be_the_invited_one(ivt):
    result = invite(ivt, email="invited@example.com")
    before = state_of(ivt)
    for impostor in (ivt["other"].user, ivt["user"].user, ivt["admin"].user):
        assert refused(lambda: services.accept_invitation(result.token, user=impostor), AccessDenied) == "email_mismatch"
    assert state_of(ivt) == before
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"


def test_the_email_comparison_ignores_case_and_padding(ivt):
    user = ivt["other"].user
    result = invite(ivt, email=f"  {user.email.upper()} ")
    assert services.accept_invitation(result.token, user=user).status == "active"


def test_a_deactivated_account_cannot_accept(ivt):
    user = ivt["other"].user
    result = invite(ivt, email=user.email)
    User.objects.filter(pk=user.pk).update(is_active=False)
    user.refresh_from_db()
    assert refused(lambda: services.accept_invitation(result.token, user=user), AccessDenied) == "account_inactive"


def test_someone_who_became_a_member_meanwhile_is_not_added_twice(ivt):
    result = invite(ivt, email="late@example.com")
    late = User.objects.create_user(email="late@example.com", password=PASSWORD)
    CompanyMembership.objects.create(company=ivt["c1"], user=late)
    assert refused(lambda: services.accept_invitation(result.token, user=late), AccessValidationError) == "already_member"
    assert CompanyMembership.objects.filter(company=ivt["c1"], user=late).count() == 1


# --- single use --------------------------------------------------------------------------------


def test_a_link_works_once(ivt):
    result = invite(ivt)
    accept_new(result)
    before = state_of(ivt)
    assert refused(lambda: accept_new(result), AccessValidationError) == "invitation_used"
    assert refused(lambda: services.preview_invitation(result.token)) == "invitation_used"
    assert state_of(ivt) == before


def test_resending_kills_the_old_link_even_for_a_caller_already_past_the_lookup(ivt, monkeypatch):
    """The row is found by digest before it is locked; a resend in between must still win."""
    old = invite(ivt, email="r@example.com")
    real = services._lock_company

    def lock_after_a_resend(company_id):
        monkeypatch.setattr(services, "_lock_company", real)
        # what a resend does: both links replaced
        Invitation.objects.filter(pk=old.invitation.pk).update(
            token_digest="0" * 64, email_token_digest="1" * 64
        )
        return real(company_id)

    monkeypatch.setattr(services, "_lock_company", lock_after_a_resend)
    assert refused(lambda: accept_new(old), AccessValidationError) == "invitation_not_found"
    assert not User.objects.filter(email="r@example.com").exists()


def test_a_company_that_is_suspended_cannot_be_joined(ivt):
    result = invite(ivt)
    ivt["c1"].status = "suspended"
    ivt["c1"].save()
    assert refused(lambda: accept_new(result), AccessDenied) == "company_suspended"
    assert not User.objects.filter(email="newbie@example.com").exists()


# --- Stage 8.1: the inviter's authority is verified, not assumed -----------------------------------


LOSSES = {
    "removed": lambda ivt: set_membership_status(SYSTEM, ivt["mgr"], "removed"),
    "demoted": lambda ivt: change_access_level(SYSTEM, ivt["mgr"], "read_only"),
    "no_manage_access": lambda ivt: clear_permission_override(SYSTEM, ivt["mgr"], "team.manage_access"),
    "no_grant": lambda ivt: clear_permission_override(SYSTEM, ivt["mgr"], "leads.delete"),
    "no_invites": lambda ivt: clear_permission_override(SYSTEM, ivt["mgr"], "team.invites"),
    "account_off": lambda ivt: User.objects.filter(pk=ivt["mgr"].user_id).update(is_active=False),
}


@pytest.mark.parametrize("loss", LOSSES)
def test_an_inviter_who_lost_authority_cannot_have_their_invitation_applied(ivt, loss):
    result = invite(ivt, "mgr", permissions=[spec("leads.delete")])
    LOSSES[loss](ivt)
    before = state_of(ivt)
    assert refused(lambda: accept_new(result), AccessValidationError) == "inviter_not_authorized"
    assert state_of(ivt) == before  # no user, membership, role, grant or audit row
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"
    # The Admin's way out: send it again, as someone who can.
    again = invite(ivt, "admin", "second@example.com", permissions=[spec("leads.delete")])
    assert accept_new(again).status == "active"


def test_even_a_default_invitation_needs_an_inviter_who_may_still_invite(ivt):
    result = invite(ivt, "inviter")
    clear_permission_override(SYSTEM, ivt["inviter"], "team.invites")
    assert refused(lambda: accept_new(result), AccessValidationError) == "inviter_not_authorized"
    set_permission_override(SYSTEM, ivt["inviter"], OverrideSpec("team.invites", "grant"))
    assert accept_new(result).status == "active"


def test_an_admin_inviter_who_was_demoted_cannot_have_an_admin_invitation_applied(ivt):
    result = invite(ivt, "admin2", access_level="admin")
    change_access_level(SYSTEM, ivt["admin2"], "user")
    assert refused(lambda: accept_new(result), AccessValidationError) == "inviter_not_authorized"


def test_activation_goes_through_the_first_activation_check(ivt, monkeypatch):
    """Not bypassed: if the check refuses, nothing of the acceptance survives."""
    def refuse(target):
        raise AccessValidationError("unauthorized_pending_grant", "refused")

    monkeypatch.setattr(access_services, "_assert_pending_access_authorized", refuse)
    result = invite(ivt, "mgr", permissions=[spec("leads.delete")])
    before = state_of(ivt)
    assert refused(lambda: accept_new(result), AccessValidationError) == "invitation_cannot_be_applied"
    assert state_of(ivt) == before


def test_the_membership_is_built_only_through_the_access_services(ivt, monkeypatch):
    calls = []
    for name in ("record_membership_created", "change_access_level", "set_permission_overrides",
                 "set_membership_status"):
        real = getattr(services, name)
        monkeypatch.setattr(services, name, lambda *a, _real=real, _name=name, **k: (calls.append(_name), _real(*a, **k))[1])
    accept_new(invite(ivt, "admin", access_level="read_only", permissions=[spec("leads.view", "deny")]))
    # (the creation-time rehearsal made the first three calls once already)
    assert calls[-4:] == [
        "record_membership_created", "change_access_level", "set_permission_overrides",
        "set_membership_status",
    ]


# --- things that changed between the invitation and its acceptance ---------------------------------


def test_a_job_role_deactivated_meanwhile_stops_the_acceptance(ivt):
    result = invite(ivt, job_roles=[ivt["sales"]])
    JobRole.objects.filter(pk=ivt["sales"].pk).update(is_active=False)
    before = state_of(ivt)
    assert refused(lambda: accept_new(result), AccessValidationError) == "invitation_cannot_be_applied"
    assert state_of(ivt) == before


def test_a_permission_retired_meanwhile_stops_the_acceptance(ivt):
    from apps.access import catalog_sync, registry

    result = invite(ivt, "admin", permissions=[spec("leads.delete")])
    catalog_sync.sync([d for d in registry.all_definitions() if d.code != "leads.delete"])
    before = state_of(ivt)
    assert refused(lambda: accept_new(result), AccessValidationError) == "invitation_cannot_be_applied"
    assert state_of(ivt) == before


def test_an_unrelated_failure_rolls_everything_back(ivt, monkeypatch):
    result = invite(ivt, job_roles=[ivt["sales"]])
    monkeypatch.setattr(services, "set_membership_status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    before = state_of(ivt)
    with pytest.raises(RuntimeError):
        accept_new(result)
    assert state_of(ivt) == before
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"


def test_two_invitations_for_two_people_do_not_interfere(ivt):
    a, b = invite(ivt, email="a@example.com"), invite(ivt, email="b@example.com")
    ma, mb = accept_new(a), accept_new(b)
    assert ma.pk != mb.pk and ma.company_id == mb.company_id == ivt["c1"].pk
    assert [e.sequence for e in AccessChangeLog.objects.filter(target=ma).order_by("sequence")] == [1, 2]
