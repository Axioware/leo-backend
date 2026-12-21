from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.accounts.models import User

pytestmark = pytest.mark.django_db


def run(*args):
    out = StringIO()
    call_command("verify_existing_accounts", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def people():
    root = User.objects.create_superuser(email="root@example.com", password="Sufficiently-long-9")
    staff = User.objects.create_user(email="staff@example.com", password="Sufficiently-long-9")
    gone = User.objects.create_user(email="gone@example.com", password="Sufficiently-long-9", is_active=False)
    return root, staff, gone


def unverified():
    return set(User.objects.filter(email_verified_at__isnull=True).values_list("email", flat=True))


def test_new_accounts_start_unverified(people):
    assert unverified() == {"root@example.com", "staff@example.com", "gone@example.com"}


def test_the_default_run_lists_and_changes_nothing(people):
    text = run()
    assert "2 unverified active account(s)" in text and "root@example.com" in text
    assert "gone@example.com" not in text and "Dry run" in text
    assert len(unverified()) == 3


def test_apply_needs_a_selector(people):
    with pytest.raises(CommandError):
        run("--apply")
    assert len(unverified()) == 3


def test_a_selector_without_apply_is_still_a_dry_run(people):
    assert "would be verified" in run("--all-superusers")
    assert len(unverified()) == 3


def test_one_named_account(people):
    run("--email", " Staff@Example.com ", "--apply")
    assert unverified() == {"root@example.com", "gone@example.com"}


def test_all_superusers_only(people):
    run("--all-superusers", "--apply")
    assert unverified() == {"staff@example.com", "gone@example.com"}


def test_a_missing_or_inactive_name_stops_everything(people):
    for bad in ("nobody@example.com", "gone@example.com"):
        with pytest.raises(CommandError):
            run("--email", "staff@example.com", "--email", bad, "--apply")
    assert len(unverified()) == 3  # not even the valid one was verified


def test_nothing_else_about_the_account_changes(people):
    root, staff, _ = people
    before = {u.pk: (u.password, u.is_active, u.is_staff, u.is_superuser, u.email, u.last_login)
              for u in User.objects.all()}
    run("--all-superusers", "--email", "staff@example.com", "--apply")
    after = {u.pk: (u.password, u.is_active, u.is_staff, u.is_superuser, u.email, u.last_login)
             for u in User.objects.all()}
    assert before == after
    root.refresh_from_db()
    assert root.email_verified_at is not None
    assert root.email_verified_at > root.created_at - timedelta(seconds=1)


def test_running_it_twice_changes_nothing_more(people):
    run("--all-superusers", "--apply")
    stamp = User.objects.get(email="root@example.com").email_verified_at
    assert "1 unverified active account(s)" in run()
    with pytest.raises(CommandError):
        run("--email", "root@example.com", "--apply")  # no longer unverified: refused
    assert User.objects.get(email="root@example.com").email_verified_at == stamp
