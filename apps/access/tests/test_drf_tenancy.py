import uuid

import pytest
from django.contrib.auth.models import AnonymousUser
from rest_framework.test import APIClient

from apps.accounts.models import Company, CompanyMembership, User

from .drf_support import GOOD_URLS, client_for, jwt_client, url

pytestmark = [pytest.mark.django_db, pytest.mark.urls(GOOD_URLS)]


def member_only(company):
    return url("probe-member-only", company)


# --- authentication ---------------------------------------------------------

def test_anonymous_gets_401(svc):
    assert APIClient().get(member_only(svc["c1"])).status_code == 401


def test_valid_jwt_for_an_active_member_is_accepted(svc):
    r = jwt_client(svc["user"].user).get(member_only(svc["c1"]))
    assert r.status_code == 200 and r.json()["membership"] == str(svc["user"].pk)


def test_bad_jwts_get_401(svc):
    assert jwt_client(svc["user"].user, expired=True).get(member_only(svc["c1"])).status_code == 401
    garbage = APIClient()
    garbage.credentials(HTTP_AUTHORIZATION="Bearer not.a.token")
    assert garbage.get(member_only(svc["c1"])).status_code == 401


def test_jwt_of_an_inactive_user_gets_401(svc):
    user = svc["user"].user
    client = jwt_client(user)
    user.is_active = False
    user.save()
    assert client.get(member_only(svc["c1"])).status_code == 401


# --- context attached to the request ---------------------------------------

def test_request_carries_company_membership_and_tenant(svc):
    r = client_for(svc["user"].user).get(member_only(svc["c1"]))
    body = r.json()
    assert r.status_code == 200
    assert body["company"] == body["tenant_company"] == str(svc["c1"].pk)
    assert body["membership"] == str(svc["user"].pk)  # the principal is the membership...
    assert body["membership"] != body["user"]  # ...not the global user


def test_the_url_alone_decides_the_company_for_a_user_in_two_companies(svc):
    both = svc["other"].user
    CompanyMembership.objects.create(company=svc["c1"], user=both, status="active")
    client = client_for(both)
    assert client.get(member_only(svc["c1"])).json()["company"] == str(svc["c1"].pk)
    assert client.get(member_only(svc["c2"])).json()["company"] == str(svc["c2"].pk)


def test_company_id_from_body_query_or_header_is_ignored(svc):
    client = client_for(svc["user"].user)
    r = client.post(
        member_only(svc["c1"]) + f"?company_id={svc['c2'].pk}&company={svc['c2'].pk}",
        {"company": str(svc["c2"].pk), "company_id": str(svc["c2"].pk)},
        format="json",
        HTTP_X_COMPANY_ID=str(svc["c2"].pk),
    )
    assert r.status_code == 200 and r.json()["company"] == str(svc["c1"].pk)


# --- who is let in ----------------------------------------------------------

def _deny_cases(svc):
    c1 = svc["c1"]
    pending = svc["member"](c1, "pend@example.com", "user", status="pending")
    removed = svc["member"](c1, "gone@example.com", "admin", status="removed")
    staff = User.objects.create_user(email="staff@example.com", password="pw-12345!x")
    staff.is_staff = staff.is_superuser = True
    staff.save()
    inactive = svc["member"](c1, "inactive@example.com", "user")
    inactive.user.is_active = False
    inactive.user.save()
    return {
        "non_member": (svc["other"].user, member_only(c1)),
        "pending": (pending.user, member_only(c1)),
        "removed": (removed.user, member_only(c1)),
        "superuser_without_membership": (staff, member_only(c1)),
        "inactive_user": (inactive.user, member_only(c1)),
        "unknown_company": (svc["user"].user, f"/companies/{uuid.uuid4()}/member-only/"),
    }


def test_everyone_without_an_active_membership_gets_the_same_404(svc):
    bodies = {}
    for name, (user, path) in _deny_cases(svc).items():
        r = client_for(user).get(path)
        assert r.status_code == 404, name
        bodies[name] = r.content
    assert len(set(bodies.values())) == 1  # indistinguishable: no oracle


def test_malformed_company_id_is_a_404_before_any_view_runs(svc):
    assert client_for(svc["user"].user).get("/companies/not-a-uuid/member-only/").status_code == 404
    assert client_for(svc["user"].user).get("/companies/123/member-only/").status_code == 404


def test_suspended_company_is_403_for_active_members_only(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    r = client_for(svc["user"].user).get(member_only(svc["c1"]))
    assert r.status_code == 403
    assert r.json()["detail"] == "This company is suspended."
    assert r.data["detail"].code == "company_suspended"
    # outsiders must not learn that the company exists or is suspended
    assert client_for(svc["other"].user).get(member_only(svc["c1"])).status_code == 404
    pending = svc["member"](svc["c1"], "p2@example.com", "user", status="pending")
    assert client_for(pending.user).get(member_only(svc["c1"])).status_code == 404


def test_suspended_company_blocks_even_admins(svc):
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    assert client_for(svc["admin"].user).get(member_only(svc["c1"])).status_code == 403


# --- no caching: changes apply on the very next request -----------------------

def test_removal_applies_on_the_next_request_even_with_a_valid_token(svc):
    client = jwt_client(svc["user"].user)
    assert client.get(member_only(svc["c1"])).status_code == 200
    CompanyMembership.objects.filter(pk=svc["user"].pk).update(status="removed")
    assert client.get(member_only(svc["c1"])).status_code == 404
    CompanyMembership.objects.filter(pk=svc["user"].pk).update(status="active")
    assert client.get(member_only(svc["c1"])).status_code == 200


def test_suspension_applies_on_the_next_request(svc):
    client = client_for(svc["user"].user)
    assert client.get(member_only(svc["c1"])).status_code == 200
    Company.objects.filter(pk=svc["c1"].pk).update(status="suspended")
    assert client.get(member_only(svc["c1"])).status_code == 403
    Company.objects.filter(pk=svc["c1"].pk).update(status="active")
    assert client.get(member_only(svc["c1"])).status_code == 200


# --- methods ------------------------------------------------------------------

def test_options_needs_membership_and_exposes_no_metadata(svc):
    ok = client_for(svc["user"].user).options(member_only(svc["c1"]))
    assert ok.status_code == 405  # metadata disabled; never a field/choice listing
    assert b"actions" not in ok.content and b"POST" not in ok.content
    assert client_for(svc["other"].user).options(member_only(svc["c1"])).status_code == 404
    assert APIClient().options(member_only(svc["c1"])).status_code == 401


def test_unimplemented_method_is_a_405_not_a_permission_error(svc):
    assert client_for(svc["user"].user).delete(member_only(svc["c1"])).status_code == 405


def test_authenticated_but_anonymous_user_object_is_not_a_member():
    from apps.common.tenancy import TenantNotFound, resolve_tenant

    with pytest.raises(TenantNotFound):
        resolve_tenant(AnonymousUser(), uuid.uuid4())
