"""
Email-first registration and verification on separate PostgreSQL connections. Each race makes
the calls genuinely overlap: the first is stopped while holding uncommitted rows or locks and
the test waits until PostgreSQL itself (pg_blocking_pids) reports the second blocked by it.
No sleeping.

Not reproduced: a real deadlock inside registration or provisioning. Both only insert rows
they create themselves inside one transaction, so no other session can hold a lock they then
need in the opposite order; the retry decorator is exercised for token issue and consume in
test_pg_email_tokens.py.
"""

import pytest
from django.core import mail
from django.db import IntegrityError, connection, transaction

from apps.access.models import AccessChangeLog
from apps.access.tests.conftest import catalog  # noqa: F401
from apps.accounts import provisioning
from apps.accounts.models import Company, CompanyMembership, User
from apps.authn import services
from apps.authn.models import EmailToken, PendingRegistration
from apps.common import tokens

pytestmark = [pytest.mark.pg, pytest.mark.django_db(transaction=True)]

PASSWORD = "Sufficiently-long-9x"
VERIFY = EmailToken.Purpose.VERIFY_EMAIL


@pytest.fixture(autouse=True)
def _enabled(settings, catalog):  # noqa: F811
    settings.SELF_REGISTRATION_ENABLED = True
    mail.outbox.clear()


def request(email="new@example.com"):
    return lambda: services.request_registration(email)


def complete(token, workspace="Acme"):
    return lambda: services.complete_registration(token, PASSWORD, workspace_name=workspace)


def link(email="new@example.com"):
    services.request_registration(email)
    return mail.outbox[-1].body.split("token=")[1].split()[0]


def race(harness, first, second, module, name, when):
    holder, gate = harness.start_paused("first", first, module, name, when=when)
    waiter = harness.start("second", second)
    harness.wait_blocked(waiter, holder)
    gate.open()
    return holder.outcome(), waiter.outcome()


def live():
    return PendingRegistration.objects.filter(used_at__isnull=True)


def code(error):
    return None if error is None else error.code


# --- two requests for one address -------------------------------------------------------------------------


def test_simultaneous_requests_leave_one_live_link_and_the_winners_link_works(harness):
    (_, e1), (_, e2) = race(harness, request(), request(), services, "_issue_pending", "after")
    assert e1 is None and e2 is None  # the loser is not an error: it quietly stands aside
    assert live().count() == 1 and PendingRegistration.objects.count() == 1  # the loser inserted nothing
    assert len(mail.outbox) == 1  # only the winner's link is in flight
    winner = mail.outbox[0].body.split("token=")[1].split()[0]
    assert live().get().token_digest == tokens.digest(winner)
    registered = services.complete_registration(winner, PASSWORD, workspace_name="Acme")
    assert registered.user.email == "new@example.com" and registered.user.email_verified_at is not None


def test_the_loser_leaves_the_transaction_usable(harness):
    """The loser's IntegrityError is handled in a savepoint: a surrounding transaction carries on."""
    results = {}

    def request_inside_a_transaction():
        with transaction.atomic():
            services.request_registration("new@example.com")
            results["still_usable"] = User.objects.count()  # would raise TransactionManagementError if poisoned
            User.objects.create_user(email="after@example.com", password=PASSWORD)

    (_, e1), (_, e2) = race(harness, request(), request_inside_a_transaction, services, "_issue_pending", "after")
    assert e1 is None and e2 is None and results["still_usable"] == 0
    assert User.objects.filter(email="after@example.com").count() == 1  # the outer transaction committed fine
    assert live().count() == 1


def test_a_later_request_retires_the_earlier_link_but_only_the_earlier_one(harness):
    first = link()
    second = link()
    with pytest.raises(services.AuthError) as caught:
        services.complete_registration(first, PASSWORD, workspace_name="Acme")
    assert caught.value.code == "token_used"
    assert services.complete_registration(second, PASSWORD, workspace_name="Acme").user.email == "new@example.com"


# --- two completions ----------------------------------------------------------------------------------------


def test_two_completions_of_one_link_only_one_wins(harness):
    token = link()
    (won, _), (lost, error) = race(harness, complete(token), complete(token, "Other"), services, "provision_workspace", "before")
    assert won.user.email == "new@example.com" and lost is None and code(error) == "token_used"
    assert (User.objects.count(), Company.objects.count(), CompanyMembership.objects.count()) == (1, 1, 1)
    membership = CompanyMembership.objects.get()
    kinds = list(AccessChangeLog.objects.filter(target=membership).order_by("sequence").values_list("kind", flat=True))
    assert kinds == ["created", "access_level", "status"]


def test_a_request_overlapping_a_completion_cannot_create_a_second_account(harness):
    token = link()
    (won, _), (_, error) = race(harness, complete(token), request(), services, "provision_workspace", "before")
    assert won.user.email_verified_at is not None and error is None
    assert User.objects.count() == 1 and Company.objects.count() == 1
    # The request raced ahead of the account and may have left one extra link; it can create nothing.
    if live().exists():
        extra_token = mail.outbox[-1].body.split("token=")[1].split()[0]
        with pytest.raises(services.AuthError) as caught:
            services.complete_registration(extra_token, PASSWORD, workspace_name="Again")
        assert caught.value.code == "account_exists"
    assert User.objects.count() == 1 and Company.objects.count() == 1


def test_two_registrations_with_the_same_workspace_name_get_distinct_addresses(harness):
    a, b = link("a@example.com"), link("b@example.com")
    (x, _), (y, _) = race(harness, complete(a), complete(b), provisioning, "_create_company", "after")
    assert x is not None and y is not None
    assert sorted(Company.objects.values_list("slug", flat=True)) == ["acme", "acme-2"]
    assert sorted(CompanyMembership.objects.values_list("status", "access_level")) == [("active", "admin")] * 2


# --- verification racing a resend (unchanged from the first Step 2 cut) --------------------------------------


def test_a_verification_overlapping_a_resend_ends_consistent(harness):
    user = User.objects.create_user(email="person@example.com", password=PASSWORD)
    issued = services.issue_token(user, VERIFY)
    (_, _), (_, _) = race(
        harness, lambda: services.verify_email(issued.token),
        lambda: services.request_verification("person@example.com"), services, "_spend", "before",
    )
    user.refresh_from_db()
    assert user.email_verified_at is not None
    assert EmailToken.objects.filter(user=user, purpose=VERIFY, used_at__isnull=True).count() == 1
    assert EmailToken.objects.filter(user=user, purpose=VERIFY).count() == 2


# --- the database itself --------------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["CASE.Test@example.com", "case.TEST@EXAMPLE.COM", "Case.Test@Example.com"])
def test_the_database_refuses_a_second_spelling_whatever_wrote_it(transactional_db, variant):
    User.objects.create_user(email="case.test@example.com", password=PASSWORD)
    with pytest.raises(IntegrityError), transaction.atomic():  # bulk_create skips save(): only the database stands in the way
        User.objects.bulk_create([User(email=variant, password="x")])
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO accounts_user (id, email, password, is_active, is_staff, is_superuser, created_at, first_name, last_name, phone) "
            "VALUES (gen_random_uuid(), %s, 'x', true, false, false, now(), '', '', '')", [variant],
        )
    assert User.objects.count() == 1


def test_the_pending_table_enforces_its_rules(transactional_db):
    from datetime import timedelta

    from django.utils import timezone

    soon = timezone.now() + timedelta(hours=1)
    PendingRegistration.objects.create(email="a@example.com", token_digest="a" * 64, expires_at=soon)
    for kwargs in (
        {"email": "a@example.com", "token_digest": "b" * 64},   # a second live link for the address
        {"email": "UPPER@example.com", "token_digest": "c" * 64},  # not lower case
        {"email": "", "token_digest": "d" * 64},                 # blank
        {"email": "e@example.com", "token_digest": "a" * 64},     # duplicate digest
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            PendingRegistration.objects.create(expires_at=soon, **kwargs)
    PendingRegistration.objects.filter(email="a@example.com").update(used_at=timezone.now())
    PendingRegistration.objects.create(email="a@example.com", token_digest="f" * 64, expires_at=soon)  # a new one once spent
