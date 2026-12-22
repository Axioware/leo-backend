"""
Stage 11.0, F1: the default job roles a company starts with.

``ensure_default_job_roles`` only ADDS what is missing; the backfill command is a dry run
unless --apply; a company added in the Django admin gets the roles in the same transaction.
Provisioning is covered in apps/authn/tests/test_provisioning.py.
"""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from apps.accounts import admin as accounts_admin
from apps.accounts import services
from apps.accounts.models import Company, CompanyMembership, JobRole, MembershipJobRole, User
from apps.accounts.services import ensure_default_job_roles, plan_default_job_roles

pytestmark = pytest.mark.django_db

DEFAULTS = dict(JobRole.DEFAULT_ROLES)
SLUGS = [slug for slug, _ in JobRole.DEFAULT_ROLES]


def company(slug, status="trial"):
    return Company.objects.create(name=slug.title(), slug=slug, status=status)


def roles(c):
    """{slug: (name, is_active)} of every role of the company."""
    return {r.slug: (r.name, r.is_active) for r in JobRole.objects.filter(company=c)}


def snapshot():
    return sorted(JobRole.objects.values_list("pk", "company_id", "slug", "name", "is_active", "updated_at"))


def all_defaults(c):
    return {slug: (name, True) for slug, name in JobRole.DEFAULT_ROLES} | {
        s: v for s, v in roles(c).items() if s not in DEFAULTS
    }


# --- the helper ---------------------------------------------------------------------------------


def test_the_seven_defaults_match_the_spec():
    assert JobRole.DEFAULT_ROLES == (
        ("sales", "Sales"), ("operations", "Operations"), ("underwriter", "Underwriter"),
        ("tc", "TC"), ("va", "VA"), ("manager", "Manager"), ("hr", "HR"),
    )


def test_an_empty_company_gets_all_seven_active():
    c = company("acme")
    result = ensure_default_job_roles(c)
    assert result == {slug: "created" for slug in SLUGS}
    assert list(result) == SLUGS  # reported in DEFAULT_ROLES order
    assert roles(c) == {slug: (name, True) for slug, name in JobRole.DEFAULT_ROLES}


def test_it_accepts_a_company_id_too():
    c = company("acme")
    ensure_default_job_roles(c.pk)
    assert len(roles(c)) == 7


def test_a_second_call_changes_nothing():
    c = company("acme")
    ensure_default_job_roles(c)
    before = snapshot()
    assert ensure_default_job_roles(c) == {slug: "present" for slug in SLUGS}
    assert snapshot() == before


def test_other_companies_are_untouched():
    a, b = company("alpha"), company("beta")
    JobRole.objects.create(company=b, name="Custom", slug="custom")
    before = snapshot()
    ensure_default_job_roles(a)
    assert roles(b) == {"custom": ("Custom", True)}
    assert set(before) <= set(snapshot())


def test_a_partial_set_is_completed_role_by_role_and_nothing_existing_changes():
    c = company("acme")
    JobRole.objects.create(company=c, name="Acquisitions", slug="sales")  # renamed default
    JobRole.objects.create(company=c, name="VA", slug="va", is_active=False)  # deactivated default
    JobRole.objects.create(company=c, name="manager", slug="team-lead")  # custom role holding a default name
    JobRole.objects.create(company=c, name="Closer", slug="closer")  # custom
    before = snapshot()
    expected = {
        "sales": "present", "operations": "created", "underwriter": "created", "tc": "created",
        "va": "inactive", "manager": "name_conflict", "hr": "created",
    }
    assert plan_default_job_roles(c) == {
        s: ("missing" if v == "created" else v) for s, v in expected.items()
    }
    assert ensure_default_job_roles(c) == expected
    assert set(before) <= set(snapshot())  # every existing row exactly as it was
    assert roles(c) == {
        "sales": ("Acquisitions", True), "va": ("VA", False), "team-lead": ("manager", True),
        "closer": ("Closer", True), "operations": ("Operations", True),
        "underwriter": ("Underwriter", True), "tc": ("TC", True), "hr": ("HR", True),
    }
    # Run again: the same answer, minus what was created.
    assert ensure_default_job_roles(c) == {
        s: ("present" if v == "created" else v) for s, v in expected.items()
    }


def test_the_name_check_ignores_case_like_the_database():
    c = company("acme")
    JobRole.objects.create(company=c, name="HUMAN RESOURCES", slug="people")
    JobRole.objects.create(company=c, name="UNDERWRITER", slug="uw")
    result = ensure_default_job_roles(c)
    assert result["underwriter"] == "name_conflict" and result["hr"] == "created"


def test_nobody_is_given_a_role():
    c = company("acme")
    user = User.objects.create_user(email="a@example.com", password="Sufficiently-long-9")
    CompanyMembership.objects.create(company=c, user=user, status="active", access_level="admin",
                                     joined_at=timezone.now())
    ensure_default_job_roles(c)
    assert MembershipJobRole.objects.count() == 0


def test_a_role_written_meanwhile_by_an_unlocked_writer_is_reported_as_stored(monkeypatch):
    """The Django admin's job-role form takes no company lock: its row wins, without an error."""
    c = company("acme")
    real = JobRole.objects.bulk_create

    def racing(objs, **kwargs):
        JobRole.objects.create(company=c, name="Sales", slug="sales")
        JobRole.objects.create(company=c, name="Tc", slug="transaction-coordinator")
        return real(objs, **kwargs)

    monkeypatch.setattr(JobRole.objects, "bulk_create", racing)
    result = ensure_default_job_roles(c)
    assert result["sales"] == "present"  # not ours: not reported as created
    assert result["tc"] == "name_conflict"  # its name was taken meanwhile: skipped, no error
    assert [s for s, v in result.items() if v == "created"] == [
        "operations", "underwriter", "va", "manager", "hr"
    ]
    assert JobRole.objects.filter(company=c).count() == 7


def test_the_company_row_is_locked_first():
    c = company("acme")
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        ensure_default_job_roles(c)
    sql = [q["sql"] for q in ctx.captured_queries]
    first = next(i for i, s in enumerate(sql) if "accounts_company" in s and "accounts_jobrole" not in s)
    assert all("accounts_jobrole" not in s for s in sql[:first])
    if connection.vendor == "postgresql":
        assert "FOR NO KEY UPDATE" in sql[first]


def test_an_unknown_company_writes_nothing():
    import uuid

    from django.db import transaction

    # No savepoint inside: an error dooms the caller's whole transaction (here, this block).
    with pytest.raises(Company.DoesNotExist), transaction.atomic():
        ensure_default_job_roles(uuid.uuid4())
    assert JobRole.objects.count() == 0


# --- the backfill command -------------------------------------------------------------------------


def run(*args):
    out = StringIO()
    call_command("seed_default_job_roles", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def existing():
    """Companies created before Stage 11.0, in every status, one partly set up."""
    cs = {s: company(s, status=s) for s in ("trial", "active", "suspended")}
    JobRole.objects.create(company=cs["active"], name="Sales", slug="sales")
    JobRole.objects.create(company=cs["active"], name="Closer", slug="closer")
    return cs


def test_the_command_is_a_dry_run_by_default(existing):
    before = snapshot()
    text = run()
    assert snapshot() == before
    assert "Dry run: nothing changed." in text
    assert "suspended (suspended)" in text
    assert "create        sales (Sales)" in text and "present       sales (Sales)" in text
    assert "= 20 create, 1 present" in text


def test_apply_adds_the_missing_roles_in_every_company_whatever_its_status(existing):
    text = run("--apply")
    assert "Applied." in text and "= 20 created, 1 present" in text
    for c in existing.values():
        assert {s for s, (_, active) in roles(c).items() if active} >= set(SLUGS)
    assert roles(existing["active"])["closer"] == ("Closer", True)  # custom role kept
    assert JobRole.objects.count() == 22
    assert MembershipJobRole.objects.count() == 0


def test_apply_twice_creates_nothing_the_second_time(existing):
    run("--apply")
    before = snapshot()
    text = run("--apply")
    assert snapshot() == before and "= 21 present" in text


def test_one_company_by_slug(existing):
    text = run("--company", "suspended", "--apply")
    assert "trial (" not in text and "= 7 created" in text
    assert len(roles(existing["suspended"])) == 7
    assert roles(existing["trial"]) == {}


def test_an_unknown_slug_is_refused_and_nothing_changes(existing):
    before = snapshot()
    with pytest.raises(CommandError, match="No company with that slug"):
        run("--company", "nope", "--apply")
    assert snapshot() == before


def test_no_companies_at_all():
    assert "= no companies" in run("--apply")


def test_the_command_reports_conflicts_and_leaves_them(existing):
    JobRole.objects.create(company=existing["trial"], name="HR", slug="people")
    JobRole.objects.filter(company=existing["active"], slug="sales").update(is_active=False)
    text = run("--apply")
    assert "name_conflict hr (HR)" in text and "inactive      sales (Sales)" in text
    assert "hr" not in roles(existing["trial"])
    assert roles(existing["active"])["sales"] == ("Sales", False)


# --- the Django admin: adding a company -----------------------------------------------------------


@pytest.fixture
def admin_client(client):
    client.force_login(User.objects.create_superuser(email="root@example.com", password="pw-12345!x"))
    return client


def add_company(client, slug="acme"):
    return client.post(reverse("admin:accounts_company_add"), {
        "name": "Acme Homes", "slug": slug, "status": "trial", "timezone": "UTC",
    })


def test_a_company_added_in_the_admin_gets_the_defaults(admin_client):
    response = add_company(admin_client)
    assert response.status_code == 302, response.content[:500]
    c = Company.objects.get(slug="acme")
    assert roles(c) == {slug: (name, True) for slug, name in JobRole.DEFAULT_ROLES}


def test_editing_a_company_in_the_admin_does_not_seed(admin_client):
    c = company("acme")
    response = admin_client.post(reverse("admin:accounts_company_change", args=[c.pk]), {
        "name": "Acme Renamed", "slug": "acme", "status": "active", "timezone": "UTC",
    })
    assert response.status_code == 302
    assert roles(c) == {}


def test_if_seeding_fails_the_admin_does_not_keep_the_company(admin_client, monkeypatch):
    def boom(company):
        raise RuntimeError("seeding failed")

    monkeypatch.setattr(accounts_admin, "ensure_default_job_roles", boom)
    with pytest.raises(RuntimeError):
        add_company(admin_client)
    assert not Company.objects.filter(slug="acme").exists() and JobRole.objects.count() == 0


def test_the_admin_uses_the_shared_helper():
    assert accounts_admin.ensure_default_job_roles is services.ensure_default_job_roles
