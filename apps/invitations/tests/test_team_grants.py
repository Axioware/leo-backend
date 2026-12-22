"""
Stage 11.0, F2 through invitations: the invitation rehearses its permissions as the inviter
through the access services, so a non-Admin inviter cannot put a grant of any Team tab in
an invitation (create or resend), even while holding it. An Admin can.

``ivt["mgr"]`` is a User holding team.invites, team.manage_access and leads.delete.
"""

import pytest

from apps.access.actors import Actor
from apps.access.exceptions import AccessDenied
from apps.access.services import OverrideSpec, set_permission_override
from apps.invitations import services
from apps.invitations.models import Invitation

from .helpers import api, invite, refused

pytestmark = pytest.mark.django_db

SYSTEM = Actor.system()
codes = pytest.mark.parametrize("code", ["team.invites", "team.lead_distribution", "team.default_seats"])


def spec(code, effect="grant"):
    return {"code": code, "effect": effect, "value": ""}


@pytest.fixture
def holding(ivt):
    for code in ("team.lead_distribution", "team.default_seats"):  # team.invites: already held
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
