"""
Stage 11.0, F2 through invitations: the invitation rehearses its permissions as the inviter
through the access services, so a non-Admin inviter cannot put a grant of any Team tab in
an invitation (create or resend), even while holding it. An Admin can.

Stage 11.4 (Decision 4): team.manage_availability carries the same flag and is covered here too,
including acceptance of an invitation whose stored grant its non-Admin inviter can no longer give
and Stage 11.3 takeover by the removing Admin.

``ivt["mgr"]`` is a User holding team.invites, team.manage_access and leads.delete.
"""

import pytest

from contextlib import contextmanager

from apps.access import services as access_services
from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.services import OverrideSpec, set_permission_override
from apps.accounts.models import CompanyMembership, User
from apps.invitations import services
from apps.invitations.models import Invitation
from apps.members import removal

from .helpers import api, emailed, invite, refused

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
CODES = ["team.invites", "team.lead_distribution", "team.default_seats", "team.manage_availability"]
codes = pytest.mark.parametrize("code", CODES)
PASSWORD = "Sufficiently-long-9x"


@contextmanager
def old_rules(monkeypatch):
    """Skip the admin-grant-only check while inviting: an invitation stored before the flag."""
    with monkeypatch.context() as m:
        m.setattr(access_services, "_assert_no_admin_only_grant", lambda *args, **kwargs: None)
        yield


def spec(code, effect="grant"):
    return {"code": code, "effect": effect, "value": ""}


@pytest.fixture
def holding(ivt):
    for code in ("team.lead_distribution", "team.default_seats", "team.manage_availability"):  # team.invites: already held
        set_permission_override(SYSTEM, ivt["mgr"], OverrideSpec(code, "grant"))
    return ivt


@codes
def test_a_manager_cannot_invite_with_the_grant(holding, code):
    before = Invitation.objects.count()
    assert refused(lambda: invite(holding, "mgr", permissions=[spec(code)]), AccessDenied) == "only_admin_grants"
    assert Invitation.objects.count() == before


@codes
def test_a_manager_may_invite_with_a_deny(holding, code):
    assert invite(holding, "mgr", permissions=[spec(code, "deny")]).invitation.permissions[0]["effect"] == "deny"


@codes
def test_an_admin_invites_with_the_grant(ivt, code):
    assert invite(ivt, "admin", permissions=[spec(code)]).invitation.permissions == [spec(code)]


@codes
def test_a_manager_cannot_take_over_an_admins_invitation_with_the_grant(holding, code):
    """Resend makes the resender responsible, so it rehearses again, as the resender."""
    result = invite(holding, "admin", permissions=[spec(code)])
    before = Invitation.objects.filter(pk=result.invitation.pk).values_list(
        "token_digest", "invited_by_id", "expires_at"
    ).get()
    call = lambda: services.resend_invitation(api(holding, "mgr"), holding["c1"].pk, result.invitation.pk)
    assert refused(call, AccessDenied) == "only_admin_grants"
    assert Invitation.objects.filter(pk=result.invitation.pk).values_list(
        "token_digest", "invited_by_id", "expires_at"
    ).get() == before
    # An Admin can.
    assert services.resend_invitation(api(holding, "admin"), holding["c1"].pk, result.invitation.pk)


@codes
def test_an_invitation_a_manager_stored_before_the_flag_cannot_be_accepted(holding, monkeypatch, code):
    with old_rules(monkeypatch):
        result = invite(holding, "mgr", permissions=[spec(code)])
    before = (User.objects.count(), CompanyMembership.objects.count())
    call = lambda: services.accept_invitation(emailed(result), password=PASSWORD)
    assert refused(call, AccessValidationError) == "inviter_not_authorized"
    assert (User.objects.count(), CompanyMembership.objects.count()) == before
    assert Invitation.objects.get(pk=result.invitation.pk).state == "pending"


@codes
def test_the_removing_admin_takes_over_such_an_invitation_and_it_then_applies(holding, monkeypatch, code):
    """Stage 11.3 takeover resends as the removing Admin, who may grant it."""
    with old_rules(monkeypatch):
        result = invite(holding, "mgr", permissions=[spec(code)])
    target = CompanyMembership.objects.get(pk=holding["mgr"].pk)
    version = removal.removal_version(target, removal.holdings(target))
    outcome = removal.remove_member(
        api(holding, "admin"), holding["c1"].pk, target.pk,
        expected_version=version, sent_invitations="take_over",
    )
    assert list(outcome.invitations_taken_over) == [result.invitation.pk]
    taken = Invitation.objects.get(pk=result.invitation.pk)
    assert taken.invited_by_id == holding["admin"].pk and taken.permissions == [spec(code)]
    member = services.accept_invitation(emailed(taken), password=PASSWORD)
    assert member.status == "active"
