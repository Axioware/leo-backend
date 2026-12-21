"""
Stage 10, step 5: ``update_profile``, the phone rule and the workspace queries of
apps.accounts.services. API tests: apps/authn/tests/test_me.py, test_my_workspaces.py and
apps/access/tests/test_company_me.py. Real overlaps on PostgreSQL: apps/authn/tests/pg/test_pg_profile.py.
"""

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.accounts.models import Company, CompanyMembership, JobRole, User
from apps.accounts.services import (
    ProfileError,
    active_job_roles,
    active_workspaces,
    assign_job_role,
    update_profile,
)
from apps.accounts.validators import validate_phone
from apps.authn import sessions

pytestmark = pytest.mark.django_db

OLD_PASSWORD, NEW_PASSWORD = "Sufficiently-long-9x", "Another-strong-pass-42"
PROTECTED = ("email", "password", "credentials_version", "email_verified_at", "is_active", "is_staff", "is_superuser")


@pytest.fixture
def person(db):
    return User.objects.create_user(
        email="person@example.com", password=OLD_PASSWORD, first_name="Alex", last_name="Morgan",
        phone="(555) 010-0100",
    )


def refused(call):
    with pytest.raises(ProfileError) as info:
        call()
    return info.value


def row(user):
    return User.objects.values(*PROTECTED, "first_name", "last_name", "phone", "last_login").get(pk=user.pk)


# --- what changes, and what never does -------------------------------------------------------------------


def test_only_the_fields_sent_change(person):
    before = row(person)
    returned = update_profile(person, {"first_name": "Sam"})
    after = row(person)
    assert returned is person and person.first_name == "Sam"
    assert after == {**before, "first_name": "Sam"}


def test_all_three_at_once(person):
    update_profile(person, {"first_name": "Sam", "last_name": "Lee", "phone": "+1 555 010 0199"})
    assert (row(person)["first_name"], row(person)["last_name"], row(person)["phone"]) == ("Sam", "Lee", "+1 555 010 0199")


def test_the_same_values_again_still_succeed(person):
    update_profile(person, {"first_name": "Alex", "phone": "(555) 010-0100"})
    assert row(person)["first_name"] == "Alex"


def test_the_instance_in_hand_can_hold_anything_only_the_named_columns_are_written(person):
    """Whatever the caller's instance holds (stale or tampered), only the profile columns go out."""
    before = row(person)
    person.password, person.credentials_version, person.email_verified_at = "forged", 99, timezone.now()
    person.is_active, person.is_staff, person.is_superuser, person.email = True, True, True, "evil@example.com"
    update_profile(person, {"last_name": "Changed"})
    after = row(person)
    assert {k: after[k] for k in PROTECTED} == {k: before[k] for k in PROTECTED}
    assert after["last_name"] == "Changed"


def test_a_stale_instance_cannot_restore_an_old_password(person):
    stale = User.objects.get(pk=person.pk)  # loaded before the password changes
    fresh = User.objects.get(pk=person.pk)
    fresh.set_password(NEW_PASSWORD)
    fresh.save()  # version 0 -> 1
    update_profile(stale, {"first_name": "Late"})
    stored = User.objects.get(pk=person.pk)
    assert stored.check_password(NEW_PASSWORD) and not stored.check_password(OLD_PASSWORD)
    assert stored.credentials_version == 1 and stored.first_name == "Late"


def test_it_cannot_undo_a_session_revocation(person):
    stale = User.objects.get(pk=person.pk)
    sessions.revoke_all_sessions(person)  # version 0 -> 1
    update_profile(stale, {"first_name": "Late"})
    assert User.objects.values_list("credentials_version", flat=True).get(pk=person.pk) == 1


def test_it_cannot_clear_a_verification(person):
    stale = User.objects.get(pk=person.pk)
    assert stale.email_verified_at is None
    User.objects.filter(pk=person.pk).update(email_verified_at=timezone.now())  # verified meanwhile
    update_profile(stale, {"first_name": "Late"})
    assert User.objects.get(pk=person.pk).email_verified_at is not None


def test_it_cannot_reactivate_an_account(person):
    stale = User.objects.get(pk=person.pk)  # still says active
    User.objects.filter(pk=person.pk).update(is_active=False)  # deactivated meanwhile
    assert refused(lambda: update_profile(stale, {"first_name": "Late"})).code == "account_inactive"
    stored = User.objects.get(pk=person.pk)
    assert stored.is_active is False and stored.first_name == "Alex"


def test_a_deleted_account_writes_nothing(person):
    stale = User.objects.get(pk=person.pk)
    User.objects.filter(pk=person.pk).delete()
    assert refused(lambda: update_profile(stale, {"first_name": "Ghost"})).code == "account_inactive"
    assert not User.objects.filter(first_name="Ghost").exists()


def test_it_never_bumps_the_credentials_version(person):
    for value in ("One", "Two", "Three"):
        update_profile(person, {"first_name": value})
    assert row(person)["credentials_version"] == 0


# --- the request body --------------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [[], ["first_name"], "first_name", None, 5, True])
def test_anything_but_an_object_is_invalid(person, body):
    assert refused(lambda: update_profile(person, body)).code == "invalid_request"


def test_an_empty_object_is_refused(person):
    assert refused(lambda: update_profile(person, {})).code == "empty_update"


def test_email_has_its_own_refusal_and_wins_over_everything(person):
    for body in ({"email": "new@example.com"}, {"email": "new@example.com", "first_name": "Sam", "is_staff": True}):
        error = refused(lambda: update_profile(person, body))
        assert (error.code, error.fields) == ("email_change_not_supported", ("email",))
    assert row(person)["email"] == "person@example.com" and row(person)["first_name"] == "Alex"


@pytest.mark.parametrize("key", [
    "password", "new_password", "is_active", "is_staff", "is_superuser", "credentials_version",
    "email_verified_at", "email_verified", "id", "pk", "last_login", "created_at", "groups",
    "user_permissions", "full_name", "Email", "first_name ", "FIRST_NAME",
])
def test_every_other_key_is_refused_and_nothing_is_written(person, key):
    before = row(person)
    error = refused(lambda: update_profile(person, {"first_name": "Sam", key: "x"}))
    assert (error.code, error.fields) == ("unknown_field", (key,))
    assert row(person) == before


def test_refused_keys_are_reported_sorted_and_bounded(person):
    body = {f"k{i:02d}" + "x" * 200: 1 for i in range(30)}
    error = refused(lambda: update_profile(person, body))
    assert error.code == "unknown_field" and len(error.fields) == 20
    assert all(len(name) <= 64 for name in error.fields) and list(error.fields) == sorted(error.fields)


# --- names -------------------------------------------------------------------------------------------------


def test_names_are_trimmed_and_nfc_normalised(person):
    update_profile(person, {"first_name": "  José  ", "last_name": "\tO'Brien \n"})
    assert (row(person)["first_name"], row(person)["last_name"]) == ("José", "O'Brien")


@pytest.mark.parametrize("name", [
    "Zoë", "Anne-Marie", "José María", "李小龙", "Ngũgĩ", "Søren", "D'Angelo", "می‌را",
    "x" * 150,
])
def test_real_names_are_kept(person, name):
    update_profile(person, {"first_name": name, "last_name": name})
    assert row(person)["first_name"] == name == row(person)["last_name"]


def test_the_first_name_is_required_the_last_name_can_be_cleared(person):
    for blank in ("", "   ", "　"):
        error = refused(lambda: update_profile(person, {"first_name": blank}))
        assert (error.code, error.fields) == ("invalid_first_name", ("first_name",))
    update_profile(person, {"last_name": "  "})
    assert row(person)["last_name"] == ""


@pytest.mark.parametrize("field", ["first_name", "last_name"])
@pytest.mark.parametrize("value", [
    "x" * 151, "Al\nex", "Al\tex", "Al\rex", "Al\x00ex", "Al\x07ex", "Al\x7fex", "Al\u0085ex",
    "Al ex", "Al ex", "Al‮ex", "Al‪ex", "Al⁦ex", "Al⁩ex", "Al\ud800ex",
    None, 5, 1.5, True, [], {"a": 1},
])
def test_bad_names_are_refused_with_a_field_code(person, field, value):
    before = row(person)
    error = refused(lambda: update_profile(person, {field: value}))
    assert (error.code, error.fields) == (f"invalid_{field}", (field,))
    assert row(person) == before


# --- phone -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("phone", [
    "(555) 010-0100", "+1 (555) 010-0100", "555.010.0100", "555-0100", "5550100", "+44 20 7946 0958",
    "123456789012345", "+1-555-010-0100",
])
def test_phones_are_kept_exactly_as_entered(person, phone):
    update_profile(person, {"phone": phone})
    assert row(person)["phone"] == phone


def test_surrounding_spaces_are_removed_and_empty_clears(person):
    update_profile(person, {"phone": "  (555) 010-0100\t"})
    assert row(person)["phone"] == "(555) 010-0100"
    for empty in ("", "   "):
        update_profile(person, {"phone": "5550100"})
        update_profile(person, {"phone": empty})
        assert row(person)["phone"] == ""


@pytest.mark.parametrize("phone", [
    "555010", "1234567890123456", "555-0100 ext 2", "call me", "+1 (555) 010-0100#", "555/010/0100",
    "５５５０１００",  # full-width digits
    "٥٥٥٠١٠٠",  # Arabic-Indic digits
    "555\n0100100", "1" + " " * 30 + "234567",  # 7 digits, but longer than the 32-character column
    5550100100, None, [], True,
])
def test_bad_phones_are_refused(person, phone):
    before = row(person)
    error = refused(lambda: update_profile(person, {"phone": phone}))
    assert (error.code, error.fields) == ("invalid_phone", ("phone",))
    assert row(person) == before


def test_the_phone_validator_alone():
    validate_phone("")  # empty: no phone, nothing to check
    validate_phone("555-0100")
    for bad in ("555-010", "abc", "+" * 10, "1234567890123456"):
        with pytest.raises(ValidationError) as info:
            validate_phone(bad)
        assert info.value.code == "invalid_phone"


# --- the workspaces of one person ------------------------------------------------------------------------


def make_member(company, user, level="user", status="active"):
    return CompanyMembership.objects.create(
        company=company, user=user, access_level=level, status=status,
        joined_at=timezone.now() if status == "active" else None,
    )


@pytest.fixture
def spread(person):
    companies = {
        name: Company.objects.create(name=name, slug=name.lower().replace(" ", "-"), status=status)
        for name, status in (
            ("beta co", "active"), ("Alpha", "active"), ("gamma", "suspended"), ("Delta", "active"),
            ("Epsilon", "active"), ("Zeta", "trial"),
        )
    }
    stranger = User.objects.create_user(email="stranger@example.com", password=OLD_PASSWORD)
    members = {
        "beta co": make_member(companies["beta co"], person, "admin"),
        "Alpha": make_member(companies["Alpha"], person, "user"),
        "gamma": make_member(companies["gamma"], person, "read_only"),
        "Delta": make_member(companies["Delta"], person, status="pending"),
        "Epsilon": make_member(companies["Epsilon"], person, status="removed"),
        "Zeta": make_member(companies["Zeta"], person),
    }
    make_member(companies["Delta"], stranger, "admin")
    return companies, members


def test_only_active_memberships_any_company_status_by_name(person, spread):
    listed = list(active_workspaces(person))
    assert [m.company.name for m in listed] == ["Alpha", "beta co", "gamma", "Zeta"]
    assert {m.company.status for m in listed} == {"active", "suspended", "trial"}
    assert all(m.user_id == person.pk and m.status == "active" for m in listed)


def test_job_roles_are_the_active_ones_by_name(person, spread):
    companies, members = spread
    alpha = companies["Alpha"]
    roles = {name: JobRole.objects.create(company=alpha, name=name, slug=name.lower()) for name in ("Sales", "Legacy", "Operations")}
    JobRole.objects.create(company=alpha, name="Unassigned", slug="unassigned")
    for role in roles.values():
        assign_job_role(members["Alpha"], role)
    JobRole.objects.filter(pk=roles["Legacy"].pk).update(is_active=False)
    listed = {m.company.name: m for m in active_workspaces(person)}
    assert [r.name for r in listed["Alpha"].active_job_roles] == ["Operations", "Sales"]
    assert listed["beta co"].active_job_roles == []
    assert [r.name for r in active_job_roles(members["Alpha"])] == ["Operations", "Sales"]


def test_an_inactive_person_has_no_workspaces(person, spread):
    User.objects.filter(pk=person.pk).update(is_active=False)
    person.refresh_from_db()
    assert list(active_workspaces(person)) == []


def test_two_queries_for_all_the_workspaces_and_their_roles(person, spread, django_assert_num_queries):
    with django_assert_num_queries(2):  # memberships with companies, then all their job roles at once
        listed = list(active_workspaces(person))
        assert len(listed) == 4 and all(m.active_job_roles == [] for m in listed)
