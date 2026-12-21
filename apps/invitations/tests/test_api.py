import json
import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from apps.access.models import AccessChangeLog
from apps.access.tests.drf_support import client_for, jwt_client
from apps.accounts.models import CompanyMembership, User
from apps.invitations import services
from apps.invitations.models import Invitation

from .helpers import emailed

pytestmark = pytest.mark.django_db

PASSWORD = "Sufficiently-long-9x"


def url(name, company, **kwargs):
    return reverse(name, kwargs={"company_id": company.pk, **kwargs})


def body(response):
    return json.loads(response.content) if response.content else None


def create(client, company, **data):
    data.setdefault("email", "newbie@example.com")
    return client.post(url("invitation-list", company), data, format="json")


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


# --- the whole life -----------------------------------------------------------------------------


def test_the_whole_life_of_an_invitation(ivt, commit):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    with commit():
        r = create(
            admin, c1, email="Life@Example.com", access_level="read_only",
            job_role_ids=[str(ivt["sales"].pk)], permissions=[{"code": "leads.view", "effect": "deny"}],
        )
    assert r.status_code == 201, r.content
    made = body(r)
    assert made["email"] == "life@example.com" and made["state"] == "pending"
    assert made["access_level"] == "read_only"
    assert made["email_sent"] is False  # the test runs the after-commit email when this block ends
    assert made["job_roles"] == [{"id": str(ivt["sales"].pk), "name": "Sales"}]
    assert made["permissions"] == [{"code": "leads.view", "effect": "deny", "value": ""}]
    assert made["invited_by"]["membership_id"] == str(ivt["admin"].pk)
    link = made["invite_url"]
    assert link.startswith("http") and "token=" in link
    assert r["Cache-Control"] == "no-store"
    # the email carries the EMAILED link, never the copy link the inviter was shown
    assert len(mail.outbox) == 1 and "token=" in mail.outbox[0].body and link not in mail.outbox[0].body
    sent = body(admin.get(url("invitation-detail", c1, invitation_id=made["id"])))
    assert sent["email_sent"] is True

    listed = body(admin.get(url("invitation-list", c1)))
    assert [i["id"] for i in listed["results"]] == [made["id"]]
    assert "invite_url" not in listed["results"][0]  # the link is not recoverable later
    one = body(admin.get(url("invitation-detail", c1, invitation_id=made["id"])))
    assert one["id"] == made["id"] and "invite_url" not in one

    with commit():
        again = admin.post(url("invitation-resend", c1, invitation_id=made["id"]))
    assert again.status_code == 200 and body(again)["invite_url"] != link
    assert again["Cache-Control"] == "no-store" and len(mail.outbox) == 2
    token = link.split("token=")[1]
    assert APIClient().post(reverse("invitation-preview"), {"token": token}, format="json").status_code == 404

    gone = admin.delete(url("invitation-detail", c1, invitation_id=made["id"]))
    assert gone.status_code == 204
    assert body(admin.get(url("invitation-list", c1)))["results"] == []
    assert body(admin.get(url("invitation-detail", c1, invitation_id=made["id"])))["state"] == "revoked"


def test_nothing_secret_is_ever_in_a_response(ivt):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    r = create(admin, c1)
    invitation = Invitation.objects.get()
    token = body(r)["invite_url"].split("token=")[1]
    responses = [
        r, admin.get(url("invitation-list", c1)),
        admin.get(url("invitation-detail", c1, invitation_id=invitation.pk)),
    ]
    for response in responses:
        assert invitation.token_digest not in response.content.decode()
        assert invitation.email_token_digest not in response.content.decode()
        assert "token_digest" not in response.content.decode() and "digest" not in response.content.decode()
    for response in responses[1:]:
        assert token not in response.content.decode()


def test_the_pending_list_is_paged_and_only_outstanding(ivt):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    for n in range(3):
        create(admin, c1, email=f"p{n}@example.com")
    old = Invitation.objects.get(email="p0@example.com")
    Invitation.objects.filter(pk=old.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    listed = body(admin.get(url("invitation-list", c1)))
    assert listed["count"] == 2
    assert {i["email"] for i in listed["results"]} == {"p1@example.com", "p2@example.com"}


# --- who may --------------------------------------------------------------------------------------


def calls(ivt):
    made = services.create_invitation(
        __import__("apps.access.actors", fromlist=["Actor"]).Actor.api(ivt["admin"]),
        ivt["c1"].pk, "target@example.com",
    ).invitation
    c = ivt["c1"]
    return [
        ("get", url("invitation-list", c), None),
        ("post", url("invitation-list", c), {"email": "x@example.com"}),
        ("get", url("invitation-detail", c, invitation_id=made.pk), None),
        ("delete", url("invitation-detail", c, invitation_id=made.pk), None),
        ("post", url("invitation-resend", c, invitation_id=made.pk), None),
    ]


def statuses(client, requests):
    return [getattr(client, m)(path, data, format="json").status_code for m, path, data in requests]


def test_anonymous_callers_get_401(ivt):
    assert statuses(APIClient(), calls(ivt)) == [401] * 5


def test_a_bad_token_gets_401_too(ivt):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer not-a-jwt")
    assert statuses(client, calls(ivt)) == [401] * 5


def test_outsiders_get_404_everywhere(ivt):
    requests = calls(ivt)
    outsider = client_for(ivt["other_admin"].user)  # an Admin, of another company
    assert statuses(outsider, requests) == [404] * 5
    stranger = client_for(User.objects.create_user(email="nobody@example.com", password=PASSWORD))
    assert statuses(stranger, requests) == [404] * 5


@pytest.mark.parametrize("who", ["user", "ro", "manager"])
def test_members_without_team_invites_get_403(ivt, who):
    assert statuses(client_for(ivt[who].user), calls(ivt)) == [403] * 5


@pytest.mark.parametrize("who", ["pending", "removed"])
def test_inactive_members_get_404(ivt, who):
    member = ivt["member"](ivt["c1"], f"{who}@example.com", "user", status=who)
    assert statuses(client_for(member.user), calls(ivt)) == [404] * 5


@pytest.mark.parametrize("who", ["admin", "inviter", "mgr"])
def test_members_with_it_get_through(ivt, who):
    client = client_for(ivt[who].user)
    requests = calls(ivt)
    assert statuses(client, requests) == [200, 201, 200, 204, 409]  # the last: already revoked
    assert create(client, ivt["c1"], email=f"{who}-new@example.com").status_code == 201


def test_an_inviter_cannot_step_above_their_authority_through_the_api(ivt):
    inviter = client_for(ivt["inviter"].user)
    r = create(inviter, ivt["c1"], access_level="admin")
    assert (r.status_code, body(r)["code"]) == (403, "not_authorized")
    r = create(client_for(ivt["mgr"].user), ivt["c1"], permissions=[{"code": "team.teams", "effect": "grant"}])
    assert (r.status_code, body(r)["code"]) == (403, "only_admin_grants")
    assert not Invitation.objects.exists()


def test_validation_and_conflicts(ivt):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    assert create(admin, c1, email="not-an-email").status_code == 400
    assert create(admin, c1, access_level="root").status_code == 400
    assert create(admin, c1, permissions=[{"code": "leads.view", "effect": "maybe"}]).status_code == 400
    assert create(admin, c1, permissions=[{"code": "no.such", "effect": "grant"}]).status_code == 400
    assert create(admin, c1, job_role_ids=["nope"]).status_code == 400
    assert admin.post(url("invitation-list", c1), {}, format="json").status_code == 400
    assert create(admin, c1).status_code == 201
    dup = create(admin, c1)
    assert (dup.status_code, body(dup)["code"]) == (409, "duplicate_invitation")
    member = create(admin, c1, email="user@example.com")
    assert (member.status_code, body(member)["code"]) == (409, "already_member")


# --- tenant isolation --------------------------------------------------------------------------------


def test_a_job_role_of_another_company_looks_like_one_that_does_not_exist(ivt):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    foreign = create(admin, c1, job_role_ids=[str(ivt["other_role"].pk)])
    missing_id = uuid.uuid4()
    missing = create(admin, c1, job_role_ids=[str(missing_id)])
    assert foreign.status_code == missing.status_code == 400
    scrub = lambda r, pk: body(r)["job_role_ids"]["0"][0].replace(str(pk), "<id>")
    assert scrub(foreign, ivt["other_role"].pk) == scrub(missing, missing_id)
    assert not Invitation.objects.exists()


def test_the_company_comes_from_the_url_only(ivt):
    admin, c1 = client_for(ivt["admin"].user), ivt["c1"]
    r = admin.post(
        url("invitation-list", c1),
        {"email": "u@example.com", "company": str(ivt["c2"].pk), "company_id": str(ivt["c2"].pk)},
        format="json",
    )
    assert r.status_code == 201
    assert Invitation.objects.get().company_id == c1.pk


def test_an_invitation_is_invisible_from_another_company(ivt):
    made = services.create_invitation(
        __import__("apps.access.actors", fromlist=["Actor"]).Actor.api(ivt["admin"]),
        ivt["c1"].pk, "inner@example.com",
    ).invitation
    other, c2 = client_for(ivt["other_admin"].user), ivt["c2"]
    for method, name in (("get", "invitation-detail"), ("delete", "invitation-detail"),
                         ("post", "invitation-resend")):
        r = getattr(other, method)(url(name, c2, invitation_id=made.pk))
        assert r.status_code == 404
    assert body(other.get(url("invitation-list", c2)))["results"] == []
    assert Invitation.objects.get(pk=made.pk).state == "pending"


def test_a_suspended_company_gets_403(ivt):
    ivt["c1"].status = "suspended"
    ivt["c1"].save()
    r = client_for(ivt["admin"].user).get(url("invitation-list", ivt["c1"]))
    assert r.status_code == 403 and body(r)["detail"] == "This company is suspended."


# --- the public endpoints ------------------------------------------------------------------------------


def public(name, **data):
    return APIClient().post(reverse(name), data, format="json")


def link_for(ivt, **kwargs):
    r = create(client_for(ivt["admin"].user), ivt["c1"], **kwargs)
    assert r.status_code == 201, r.content
    return body(r)["invite_url"].split("token=")[1]


def mailed_for(ivt, **kwargs):
    """The EMAILED-link token of a new invitation: the one a brand-new invitee accepts with."""
    link_for(ivt, **kwargs)
    return emailed(Invitation.objects.get(email=kwargs.get("email", "newbie@example.com")))


def test_preview_then_accept_as_a_new_user(ivt):
    token = mailed_for(ivt, email="fresh@example.com", job_role_ids=[str(ivt["sales"].pk)],
                       access_level="read_only")
    preview = public("invitation-preview", token=token)
    assert preview.status_code == 200
    assert body(preview) == {
        "company_name": "Alpha", "email": "fresh@example.com", "access_level": "read_only",
        "expires_at": body(preview)["expires_at"], "user_exists": False,
        "next_step": "create_account",
    }
    assert preview["Cache-Control"] == "no-store"
    r = public("invitation-accept", token=token, password=PASSWORD, first_name="Fay")
    assert r.status_code == 201, r.content
    data = body(r)
    assert (data["status"], data["access_level"], data["company_id"]) == ("active", "read_only", str(ivt["c1"].pk))
    assert CompanyMembership.objects.get(pk=data["membership_id"]).job_roles.count() == 1
    assert User.objects.get(email="fresh@example.com").check_password(PASSWORD)
    assert "token" not in r.content.decode() and "password" not in r.content.decode()


def test_an_existing_user_accepts_with_their_login(ivt):
    user = ivt["other"].user
    token = link_for(ivt, email=user.email)
    assert body(public("invitation-preview", token=token))["user_exists"] is True
    r = jwt_client(user).post(reverse("invitation-accept"), {"token": token}, format="json")
    assert r.status_code == 201, r.content
    assert CompanyMembership.objects.filter(user=user, company=ivt["c1"], status="active").exists()


def test_an_existing_account_cannot_be_claimed_without_signing_in(ivt):
    user = ivt["other"].user
    token = link_for(ivt, email=user.email)
    r = public("invitation-accept", token=token, password=PASSWORD)
    assert (r.status_code, body(r)["code"]) == (401, "login_required")
    assert not CompanyMembership.objects.filter(user=user, company=ivt["c1"]).exists()


def test_the_wrong_signed_in_user_is_refused(ivt):
    token = link_for(ivt, email="invited@example.com")
    r = jwt_client(ivt["user"].user).post(reverse("invitation-accept"), {"token": token}, format="json")
    assert (r.status_code, body(r)["code"]) == (403, "email_mismatch")
    assert "invited@example.com" not in r.content.decode()


@pytest.mark.parametrize("token", ["", "garbage", "a" * 43, "a" * 4000])
def test_an_invalid_token_is_404(ivt, token):
    for name in ("invitation-preview", "invitation-accept"):
        r = public(name, token=token, password=PASSWORD)
        assert r.status_code in (400, 404)


def test_a_used_revoked_or_expired_link_is_410(ivt):
    token = mailed_for(ivt, email="used@example.com")
    public("invitation-accept", token=token, password=PASSWORD)
    for name in ("invitation-preview", "invitation-accept"):
        r = public(name, token=token, password=PASSWORD)
        assert (r.status_code, body(r)["code"]) == (410, "invitation_used")

    token = link_for(ivt, email="rev@example.com")
    invitation = Invitation.objects.get(email="rev@example.com")
    client_for(ivt["admin"].user).delete(url("invitation-detail", ivt["c1"], invitation_id=invitation.pk))
    assert body(public("invitation-preview", token=token))["code"] == "invitation_revoked"

    token = link_for(ivt, email="old@example.com")
    Invitation.objects.filter(email="old@example.com").update(expires_at=timezone.now() - timedelta(seconds=1))
    r = public("invitation-accept", token=token, password=PASSWORD)
    assert (r.status_code, body(r)["code"]) == (410, "invitation_expired")


def test_the_token_never_travels_in_a_url(ivt):
    token = link_for(ivt)
    for name in ("invitation-preview", "invitation-accept"):
        assert APIClient().get(f"{reverse(name)}?token={token}").status_code == 405


def test_a_weak_password_is_a_400_and_changes_nothing(ivt):
    token = mailed_for(ivt, email="weak@example.com")
    r = public("invitation-accept", token=token, password="password")
    assert (r.status_code, body(r)["code"]) == (400, "invalid_password")
    assert not User.objects.filter(email="weak@example.com").exists()
    assert Invitation.objects.get(email="weak@example.com").state == "pending"
    assert public("invitation-accept", token=token).status_code == 400  # password required


def test_the_inviter_losing_authority_is_a_409(ivt):
    from apps.access.actors import Actor
    from apps.access.services import set_membership_status

    token = mailed_for(ivt, email="late@example.com")
    set_membership_status(Actor.system(), ivt["admin"], "removed")
    r = public("invitation-accept", token=token, password=PASSWORD)
    assert (r.status_code, body(r)["code"]) == (409, "inviter_not_authorized")


def test_the_public_endpoints_are_throttled(ivt, monkeypatch):
    monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {"invitation_token": "3/min"})
    codes = [public("invitation-preview", token="nothing").status_code for _ in range(5)]
    assert codes[:3] == [404] * 3 and codes[3:] == [429, 429]


def test_acceptance_does_not_depend_on_the_inviters_session(ivt):
    """No hidden authentication: the same call works with no credentials at all."""
    token = mailed_for(ivt, email="anon@example.com")
    assert public("invitation-accept", token=token, password=PASSWORD).status_code == 201


def test_token_length_limit_is_the_one_in_tokens(ivt):
    from apps.invitations import tokens

    for name in ("invitation-preview", "invitation-accept"):
        too_long = public(name, token="a" * (tokens.MAX_TOKEN_LENGTH + 1))
        assert too_long.status_code == 400  # rejected by the serializer, same limit as the service
        at_limit = public(name, token="a" * tokens.MAX_TOKEN_LENGTH)
        assert at_limit.status_code == 404  # well formed, simply unknown
        non_ascii = public(name, token="é" * 43)
        assert non_ascii.status_code == 404 and body(non_ascii)["code"] == "invitation_not_found"
