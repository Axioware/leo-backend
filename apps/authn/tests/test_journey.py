"""
One invitee through the whole of Stage 10, over the real API with real tokens (no service shortcuts):

  1. an Admin invites an address                     (Stage 9 / Step 8: two links)
  2. the copy link asks for the emailed link          (send-link, to the invited address only)
  3. the emailed link is previewed                    (next_step = create_account)
  4. the emailed link is accepted with a password     (account created, email verified)
  5. the new member signs in                          (Step 3)
  6. their workspaces are listed                      (Step 5)
  7. the company's members list is opened             (Step 7: basic view for a plain User)
  8. the password is changed                          (Step 4: a new pair for this device)
  9. the old access and refresh tokens are refused    (credentials version + blacklist)
"""

import re

import pytest
from django.core import mail
from django.urls import reverse

from apps.access.tests.drf_support import client_for
from apps.accounts.models import CompanyMembership, User

from .helpers import bearer, fresh_ip, login, post

pytestmark = pytest.mark.django_db

PASSWORD = "Journey-password-42"
NEW_PASSWORD = "Journey-password-new-77"


@pytest.fixture
def sent(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


def token_in(message):
    return re.search(r"token=([A-Za-z0-9_-]+)", message.body).group(1)


def test_an_invitee_goes_from_invitation_to_a_changed_password(ivt, sent):
    c1 = ivt["c1"]
    admin = client_for(ivt["admin"].user)

    # 1. Invite. The response carries only the copy link.
    with sent():
        created = admin.post(reverse("invitation-list", kwargs={"company_id": c1.pk}),
                             {"email": "Journey@Example.com", "job_role_ids": [str(ivt["sales"].pk)]}, format="json")
    assert created.status_code == 201, created.content
    copy_token = created.json()["invite_url"].split("token=")[1]
    first_email = mail.outbox[-1]
    assert copy_token not in first_email.body

    # The copy link alone cannot create the account.
    refused = post("invitation-accept", {"token": copy_token, "password": PASSWORD})
    assert (refused.status_code, refused.json()["code"]) == (403, "email_confirmation_required")
    preview = post("invitation-preview", {"token": copy_token})
    assert preview.json()["next_step"] == "confirm_email"

    # 2. Ask for the emailed link with the copy token: it goes to the invited address only.
    mail.outbox.clear()
    with sent():
        asked = post("invitation-send-link", {"token": copy_token})
    assert asked.status_code == 202
    (message,) = mail.outbox
    assert message.to == ["journey@example.com"]
    emailed = token_in(message)
    assert emailed != copy_token and emailed != token_in(first_email)  # the first emailed link was replaced

    # 3. Preview the emailed link.
    preview = post("invitation-preview", {"token": emailed})
    assert preview.status_code == 200
    assert (preview.json()["email"], preview.json()["next_step"]) == ("journey@example.com", "create_account")

    # 4. Accept it: the account is created and the email recorded as verified.
    accepted = post("invitation-accept", {"token": emailed, "password": PASSWORD, "first_name": " Jo ",
                                          "last_name": "Urney"})
    assert accepted.status_code == 201, accepted.content
    membership_id = accepted.json()["membership_id"]
    user = User.objects.get(email="journey@example.com")
    assert (user.first_name, user.last_name) == ("Jo", "Urney")
    assert user.email_verified_at is not None
    assert post("invitation-accept", {"token": emailed, "password": PASSWORD}).status_code == 410  # single use

    # 5. Sign in.
    signed_in = login("journey@example.com", PASSWORD)
    assert signed_in.status_code == 200, signed_in.content
    old = signed_in.json()
    me = bearer(old["access"])

    # 6. Workspaces: exactly the one just joined.
    workspaces = me.get(reverse("auth-me-workspaces"))
    assert workspaces.status_code == 200
    items = workspaces.json()["results"]
    assert [i["id"] for i in items] == [str(c1.pk)]
    assert items[0]["membership"]["id"] == membership_id

    # 7. The members list: a plain User gets the basic view, and sees themself in it.
    members = me.get(reverse("member-list", kwargs={"company_id": c1.pk}))
    assert members.status_code == 200, members.content
    rows = members.json()["results"]
    mine = next(r for r in rows if r["id"] == membership_id)
    assert mine["full_name"] == "Jo Urney" and [r["name"] for r in mine["job_roles"]] == ["Sales"]
    assert all("email" not in r and "permissions" not in r for r in rows)
    other_company = me.get(reverse("member-list", kwargs={"company_id": ivt["c2"].pk}))
    assert other_company.status_code == 404

    # 8. Change the password: this device gets a new pair.
    changed = me.post(reverse("auth-password-change"),
                      {"current_password": PASSWORD, "new_password": NEW_PASSWORD}, format="json")
    assert changed.status_code == 200, changed.content
    new = changed.json()
    assert new["access"] != old["access"] and new["refresh"] != old["refresh"]

    # 9. The old tokens are dead; the new ones work; only the new password signs in.
    assert me.get(reverse("auth-me")).status_code == 401
    assert me.get(reverse("member-list", kwargs={"company_id": c1.pk})).status_code == 401
    assert post("auth-refresh", {"refresh": old["refresh"]}).status_code == 401
    assert bearer(new["access"]).get(reverse("auth-me")).status_code == 200
    assert bearer(new["access"]).get(reverse("member-list", kwargs={"company_id": c1.pk})).status_code == 200
    assert post("auth-refresh", {"refresh": new["refresh"]}).status_code == 200
    assert login("journey@example.com", PASSWORD, ip=fresh_ip()).status_code == 401
    assert login("journey@example.com", NEW_PASSWORD, ip=fresh_ip()).status_code == 200
    assert CompanyMembership.objects.get(pk=membership_id).status == "active"
