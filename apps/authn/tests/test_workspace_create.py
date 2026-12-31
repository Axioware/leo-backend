"""
Creating ANOTHER workspace (Stage 10, step 6): ``accounts.provisioning.create_additional_workspace``
and POST /api/v1/auth/me/workspaces/.

Off unless WORKSPACE_CREATION_ENABLED; a verified, active account; at most three workspaces created
this way per account, ever, counted on ``Company.created_by`` (which only this path sets).
"""

from io import StringIO

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.access.actors import Actor
from apps.access.models import AccessChangeLog
from apps.access.services import change_access_level, set_membership_status
from apps.access.tests.drf_support import jwt_client
from apps.accounts import provisioning
from apps.accounts.models import Company, CompanyMembership, User
from apps.accounts.provisioning import (
    ProvisioningError,
    clean_name,
    create_additional_workspace,
    created_workspace_count,
    provision_workspace,
)
from apps.accounts.validators import has_forbidden_characters
from apps.authn import sessions

from .helpers import PASSWORD, bearer, tokens_for

pytestmark = pytest.mark.django_db

URL = reverse("auth-me-workspaces")
ITEM_KEYS = {"id", "name", "slug", "status", "timezone", "membership"}
SYSTEM = Actor.system()
# (NEL, U+0085, is a control too, but str.split() collapses it to a space like a tab, as before step 6.)
FORBIDDEN = ["\x00", "\x07", "\x1b", "\x7f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
             "\u2066", "\u2067", "\u2068", "\u2069", "\ud800"]


@pytest.fixture(autouse=True)
def _catalog(catalog):  # noqa: F811  (the access services need the permission catalog)
    return catalog


@pytest.fixture
def enabled(settings):
    settings.WORKSPACE_CREATION_ENABLED = True


def verified_user(email="me@example.com"):
    user = User.objects.create_user(email=email, password=PASSWORD)
    User.objects.filter(pk=user.pk).update(email_verified_at=timezone.now())
    return User.objects.get(pk=user.pk)


@pytest.fixture
def me(db):
    return verified_user()


def snapshot():
    """Every company, membership and audit row, as stored."""
    return (
        sorted(Company.objects.values_list("id", "name", "slug", "status", "timezone", "created_by_id")),
        sorted(CompanyMembership.objects.values_list("id", "company_id", "user_id", "status", "access_level")),
        sorted(AccessChangeLog.objects.values_list("id", "target_id", "kind")),
    )


def create(client, data):
    return client.post(URL, data, format="json")


def no_store(response):
    return response["Cache-Control"] == "no-store"


# --- the setting ------------------------------------------------------------------------------------------


def test_creation_is_off_unless_explicitly_enabled_and_the_limit_is_three():
    from django.conf import settings as live

    assert live.WORKSPACE_CREATION_ENABLED is False
    assert live.WORKSPACE_CREATION_LIMIT == 3
    assert live.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["workspace_create"] == "5/hour"


def test_the_service_refuses_too_when_off(me):
    before = snapshot()
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, "Another")
    assert caught.value.code == "workspace_creation_disabled"
    assert snapshot() == before


# --- the service --------------------------------------------------------------------------------------------


def test_a_new_trial_workspace_with_the_caller_as_admin_and_creator(enabled, me):
    workspace = create_additional_workspace(me, "  Second   Office ", "America/Denver")
    company, membership = workspace.company, workspace.membership
    assert (company.name, company.slug, company.status, company.timezone) == (
        "Second Office", "second-office", "trial", "America/Denver")
    assert Company.objects.get(pk=company.pk).created_by_id == me.pk
    assert (membership.user_id, membership.status, membership.access_level) == (me.pk, "active", "admin")
    entries = AccessChangeLog.objects.filter(target=membership).order_by("sequence")
    assert [e.kind for e in entries] == ["created", "access_level", "status"]  # built by the access services
    assert all(e.source == "system" and e.actor_id is None and e.operator_id is None for e in entries)  # like registration


def test_other_companies_memberships_and_audit_rows_are_untouched(enabled, me):
    stranger = verified_user("stranger@example.com")
    provision_workspace(stranger, "Theirs")
    provision_workspace(me, "Mine from registration")
    before = snapshot()
    workspace = create_additional_workspace(me, "New")
    after = snapshot()
    new_company = {workspace.company.pk}
    assert [r for r in after[0] if r[0] not in new_company] == before[0]
    assert [r for r in after[1] if r[1] not in new_company] == before[1]
    assert [r for r in after[2] if r[1] != workspace.membership.pk] == before[2]


def test_the_fourth_creation_is_refused_and_writes_nothing(enabled, me):
    for n in range(3):
        create_additional_workspace(me, f"W{n}")
    before = snapshot()
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, "W3")
    assert caught.value.code == "workspace_limit_reached"
    assert snapshot() == before
    assert created_workspace_count(me) == 3


def three(me):
    return [create_additional_workspace(me, f"W{n}") for n in range(3)]


def refused_fourth(me):
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, "One more")
    return caught.value.code == "workspace_limit_reached"


def test_scenario_1_a_status_change_does_not_free_a_place(enabled, me):
    made = three(me)
    Company.objects.filter(pk=made[0].company.pk).update(status="active")
    Company.objects.filter(pk=made[1].company.pk).update(status="suspended")
    assert created_workspace_count(me) == 3 and refused_fourth(me)


def test_scenario_2_an_access_level_change_does_not_free_a_place(enabled, me):
    made = three(me)
    other = verified_user("other@example.com")
    second_admin = CompanyMembership.objects.create(company=made[0].company, user=other)
    change_access_level(SYSTEM, second_admin, "admin")
    set_membership_status(SYSTEM, second_admin, "active")
    change_access_level(SYSTEM, made[0].membership, "read_only")
    assert CompanyMembership.objects.get(pk=made[0].membership.pk).access_level == "read_only"
    assert created_workspace_count(me) == 3 and refused_fourth(me)


def test_scenario_3_removal_from_a_created_workspace_does_not_free_a_place(enabled, me):
    made = three(me)
    other = verified_user("other@example.com")
    second_admin = CompanyMembership.objects.create(company=made[0].company, user=other)
    change_access_level(SYSTEM, second_admin, "admin")
    set_membership_status(SYSTEM, second_admin, "active")
    set_membership_status(SYSTEM, made[0].membership, "removed")
    assert created_workspace_count(me) == 3 and refused_fourth(me)


def test_scenario_4_workspaces_created_by_others_do_not_count(enabled, me):
    other = verified_user("other@example.com")
    for n in range(3):
        theirs = create_additional_workspace(other, f"Theirs {n}")
        joined = CompanyMembership.objects.create(company=theirs.company, user=me)
        change_access_level(SYSTEM, joined, "admin")
        set_membership_status(SYSTEM, joined, "active")
    assert created_workspace_count(me) == 0
    assert len(three(me)) == 3


def test_scenario_5_null_creator_workspaces_do_not_count(enabled, me):
    for n in range(4):  # registration and operator workspaces, where the caller is Admin
        provision_workspace(me, f"Registered {n}")
    Company.objects.create(name="Older", slug="older")  # a workspace from before step 6
    assert Company.objects.filter(created_by__isnull=True).count() == 5
    assert created_workspace_count(me) == 0
    assert len(three(me)) == 3 and refused_fourth(me)


def test_an_unverified_account_is_refused(enabled):
    user = User.objects.create_user(email="new@example.com", password=PASSWORD)
    before = snapshot()
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(user, "Mine")
    assert caught.value.code == "email_not_verified" and snapshot() == before


def test_an_inactive_or_deleted_account_is_refused(enabled, me):
    stale = User.objects.get(pk=me.pk)  # still says active
    User.objects.filter(pk=me.pk).update(is_active=False)
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(stale, "Mine")
    assert caught.value.code == "account_inactive"
    ghost = User(pk=__import__("uuid").uuid4(), email="ghost@example.com", is_active=True)
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(ghost, "Mine")
    assert caught.value.code == "account_inactive"
    assert not Company.objects.exists()


@pytest.mark.parametrize("name", ["", "   ", None, 5, "x" * 256])
def test_invalid_names_are_refused(enabled, me, name):
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, name)
    assert caught.value.code == "invalid_name" and not Company.objects.exists()


@pytest.mark.parametrize("ch", FORBIDDEN)
def test_names_with_forbidden_characters_are_refused(enabled, me, ch):
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, f"Acme{ch}Homes")
    assert caught.value.code == "invalid_name" and not Company.objects.exists()


@pytest.mark.parametrize("tz", ["Mars/Base", "utc ", "../etc"])
def test_invalid_timezones_are_refused(enabled, me, tz):
    with pytest.raises(ProvisioningError) as caught:
        create_additional_workspace(me, "Mine", tz)
    assert caught.value.code == "invalid_timezone" and not Company.objects.exists()


def test_created_by_can_only_be_the_owner(me):
    other = verified_user("other@example.com")
    with pytest.raises(ValueError):
        provision_workspace(me, "Mine", created_by=other)
    assert not Company.objects.exists()


# --- registration and the operator command: no creator, no limit -----------------------------------------------


def test_registration_and_operator_workspaces_keep_a_null_creator_and_are_not_limited(enabled, me):
    three(me)
    registered = provision_workspace(me, "Registration path")  # what complete_registration calls
    call_command("create_workspace", "--owner-email", me.email, "--name", "Operator path", "--apply", stdout=StringIO())
    assert Company.objects.get(pk=registered.company.pk).created_by_id is None
    assert Company.objects.get(name="Operator path").created_by_id is None
    assert created_workspace_count(me) == 3


def test_a_completed_registration_leaves_created_by_null(settings, sent):
    settings.SELF_REGISTRATION_ENABLED = True
    with sent():
        assert APIClient().post(reverse("auth-register"), {"email": "new@example.com"}, format="json").status_code == 202
    token = mail.outbox[-1].body.split("token=")[1].split()[0]
    response = APIClient().post(reverse("auth-register-complete"), {
        "token": token, "password": PASSWORD, "workspace_name": "First", "first_name": "Ann", "last_name": "Lee",
    }, format="json")
    assert response.status_code == 201, response.content
    assert Company.objects.get().created_by_id is None


# --- the name rule (D5), shared by every provisioning path --------------------------------------------------------


def test_whitespace_still_collapses_as_before():
    assert clean_name("  Acme\tHomes\nWest\r\n  ") == "Acme Homes West"
    assert clean_name("Acme\u2028Homes\u2029West") == "Acme Homes West"  # str.split() treats them as space


@pytest.mark.parametrize("ch", FORBIDDEN)
def test_registration_and_the_operator_command_refuse_the_same_characters(me, ch):
    with pytest.raises(ProvisioningError) as caught:
        provision_workspace(me, f"Acme{ch}Homes")
    assert caught.value.code == "invalid_name"
    with pytest.raises(CommandError):
        call_command("create_workspace", "--owner-email", me.email, "--name", f"Acme{ch}Homes", "--apply",
                     stdout=StringIO())
    assert not Company.objects.exists()


def test_registration_completion_refuses_a_bidi_override_in_the_workspace_name(settings, sent):
    settings.SELF_REGISTRATION_ENABLED = True
    with sent():
        APIClient().post(reverse("auth-register"), {"email": "new@example.com"}, format="json")
    token = mail.outbox[-1].body.split("token=")[1].split()[0]
    response = APIClient().post(reverse("auth-register-complete"), {
        "token": token, "password": PASSWORD, "workspace_name": "Acme\u202eemoH", "first_name": "Ann", "last_name": "Lee",
    }, format="json")
    assert response.status_code == 400 and response.json()["code"] == "invalid_name"
    assert not User.objects.exists() and not Company.objects.exists()


def test_the_shared_character_check():
    assert not has_forbidden_characters("Acme Homes – Ünïcödé 東京 🏠")
    for ch in FORBIDDEN + ["\t", "\n", "\u0085", "\u2028", "\u2029"]:
        assert has_forbidden_characters(f"a{ch}b"), repr(ch)


# --- the endpoint ----------------------------------------------------------------------------------------------


def test_201_with_exactly_the_list_item(enabled, me):
    client = jwt_client(me)
    response = create(client, {"name": "My New Workspace", "timezone": "UTC"})
    assert response.status_code == 201 and no_store(response)
    body = response.json()
    assert set(body) == ITEM_KEYS
    assert (body["name"], body["slug"], body["status"], body["timezone"]) == ("My New Workspace", "my-new-workspace", "trial", "UTC")
    assert body["membership"]["access_level"] == "admin" and body["membership"]["job_roles"] == []
    listed = client.get(URL).json()["results"]
    assert [item for item in listed if item["id"] == body["id"]] == [body]  # the very same item
    assert Company.objects.get(pk=body["id"]).created_by_id == me.pk


def test_the_timezone_is_optional(enabled, me):
    response = create(jwt_client(me), {"name": "Mine"})
    assert response.status_code == 201 and response.json()["timezone"] == "UTC"


def test_the_new_workspace_opens_at_once_with_the_same_token(enabled, me):
    pair = tokens_for(me.email)
    client = bearer(pair["access"])
    company_id = create(client, {"name": "Mine"}).json()["id"]
    opened = client.get(reverse("company-me", kwargs={"company_id": company_id}))
    assert opened.status_code == 200
    body = opened.json()
    assert body["membership"]["access_level"] == "admin"
    from apps.access.resolver import get_effective

    membership = CompanyMembership.objects.get(company_id=company_id, user=me)
    assert body["permissions"] == dict(get_effective(membership).values)  # the Admin's full set, as enforced
    assert body["permissions"]["leads.scope"] == "all" and body["permissions"]["team.invites"] is True


def test_unverified_is_403(enabled):
    user = User.objects.create_user(email="new@example.com", password=PASSWORD)
    response = create(jwt_client(user), {"name": "Mine"})
    assert response.status_code == 403 and no_store(response)
    assert response.json() == {"detail": "Verify your email address before creating a workspace.", "code": "email_not_verified"}


def test_the_limit_is_403(enabled, me):
    client = jwt_client(me)
    for n in range(3):
        assert create(client, {"name": f"W{n}"}).status_code == 201
    response = create(client, {"name": "W3"})
    assert response.status_code == 403 and no_store(response)
    assert response.json() == {"detail": "An account can create at most 3 workspaces.", "code": "workspace_limit_reached"}
    assert Company.objects.count() == 3


@pytest.mark.parametrize("data", [{}, {"name": ""}, {"name": None}, {"name": 7}, {"name": "x" * 256}, {"name": "A\u202eB"}])
def test_invalid_names_are_400(enabled, me, data):
    response = create(jwt_client(me), data)
    assert response.status_code == 400 and response.json()["code"] == "invalid_name" and no_store(response)
    assert not Company.objects.exists()


@pytest.mark.parametrize("tz", ["Mars/Base", "", None, 3, ["UTC"]])
def test_invalid_timezones_are_400(enabled, me, tz):
    response = create(jwt_client(me), {"name": "Mine", "timezone": tz})
    assert response.status_code == 400 and response.json()["code"] == "invalid_timezone"
    assert not Company.objects.exists()


@pytest.mark.parametrize("key", ["created_by", "company_id", "slug", "status", "access_level", "id", "owner", "membership"])
def test_every_other_field_is_refused_not_ignored(enabled, me, key):
    response = create(jwt_client(me), {"name": "Mine", key: "x"})
    assert response.status_code == 400 and no_store(response)
    assert response.json() == {"detail": "Only name and timezone can be sent.", "code": "unknown_field", "fields": [key]}
    assert not Company.objects.exists()


def test_a_body_that_is_not_an_object_is_400(enabled, me):
    response = create(jwt_client(me), ["Mine"])
    assert response.status_code == 400 and response.json()["code"] == "invalid_request"


@pytest.mark.parametrize("fmt", ["multipart", None])
def test_form_bodies_are_415(enabled, me, fmt):
    client = jwt_client(me)
    response = (client.post(URL, {"name": "Mine"}, format=fmt) if fmt
                else client.post(URL, "name=Mine", content_type="application/x-www-form-urlencoded"))
    assert response.status_code == 415 and not Company.objects.exists()


def test_when_off_it_is_404_for_everyone_and_counts_nothing(me):
    unverified = User.objects.create_user(email="new@example.com", password=PASSWORD)
    for user in (me, unverified):
        for _ in range(7):
            response = create(jwt_client(user), {"name": "Mine"})
            assert response.status_code == 404 and no_store(response)
            assert response.json() == {"detail": "Not found."}
    assert not Company.objects.exists()


def test_reading_still_works_when_off(me):
    assert jwt_client(me).get(URL).status_code == 200


def test_signed_out_revoked_and_disabled_are_401(enabled, me):
    pair = tokens_for(me.email)
    assert create(APIClient(), {"name": "Mine"}).status_code == 401
    sessions.revoke_all_sessions(me)
    assert create(bearer(pair["access"]), {"name": "Mine"}).status_code == 401
    other = verified_user("other@example.com")
    client = jwt_client(other)
    User.objects.filter(pk=other.pk).update(is_active=False)
    response = create(client, {"name": "Mine"})
    assert response.status_code == 401 and no_store(response)
    assert not Company.objects.exists()


def test_disabled_between_sign_in_and_creation_is_403(enabled, me, monkeypatch):
    from apps.authn import views

    real = views.create_additional_workspace

    def meanwhile(user, name, tz):
        User.objects.filter(pk=user.pk).update(is_active=False)  # commits after authentication
        return real(user, name, tz)

    monkeypatch.setattr(views, "create_additional_workspace", meanwhile)
    response = create(jwt_client(me), {"name": "Mine"})
    assert response.status_code == 403 and response.json()["code"] == "account_inactive"
    assert not Company.objects.exists()


def test_an_invited_unverified_account_signs_in_and_lists_but_cannot_create(enabled, ivt):
    user = User.objects.create_user(email="invited@example.com", password=PASSWORD)  # as invitation acceptance makes it
    pair = tokens_for(user.email)  # signing in needs no verification
    client = bearer(pair["access"])
    assert client.get(URL).status_code == 200
    assert create(client, {"name": "Mine"}).json()["code"] == "email_not_verified"


def test_creation_is_throttled_per_account_and_reading_is_not(enabled, me):
    client = jwt_client(me)
    codes = [create(client, {"name": f"W{n}"}).status_code for n in range(5)]
    assert codes == [201, 201, 201, 403, 403]  # refused attempts count too
    throttled = create(client, {"name": "W5"})
    assert throttled.status_code == 429 and no_store(throttled)
    assert throttled.json() == {"detail": "Too many requests. Try again later.", "code": "throttled"}
    assert int(throttled["Retry-After"]) > 0
    for _ in range(10):
        assert client.get(URL).status_code == 200
    other = verified_user("other@example.com")
    assert create(jwt_client(other), {"name": "Theirs"}).status_code == 201


def test_query_count(enabled, me, django_assert_max_num_queries):
    # A fixed cost (sign-in lookup, user lock, count, company with savepoint, membership, three access
    # service changes with their audit rows, the list-shaped answer); measured, so growth is noticed.
    # 39 until Stage 11.0; +4 for the default job roles (company lock, read of the existing roles,
    # one bulk insert of the seven, the re-read that reports what was stored).
    # 45 from Stage L1a: +2 for the default boards and stages (one bulk insert each; the company is
    # new, so seed_new_company_boards needs no lock or read).
    # 48 from D2.2c-1: +3 for the default move-form options (one bulk insert each of the cold and
    # dead reasons, the cancellation categories and their reasons; no lock or read, likewise).
    # 49 from D2.2c-2 Phase 1: +1 for the default deal types (one bulk insert; the company row is
    # already locked by ensure_default_job_roles in the same transaction).
    client = jwt_client(me)
    with django_assert_max_num_queries(49):
        assert create(client, {"name": "Mine"}).status_code == 201



def test_the_column_is_nullable_protected_indexed_and_not_editable():
    field = Company._meta.get_field("created_by")
    assert field.null and field.db_index and not field.editable
    assert field.remote_field.on_delete.__name__ == "PROTECT"
    from django.contrib import admin as django_admin

    company_admin = django_admin.site._registry[Company]
    assert "created_by" in company_admin.readonly_fields
    assert "created_by" not in company_admin.get_form(None).base_fields
