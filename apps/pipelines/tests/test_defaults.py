"""Stage L1a: default boards, the backfill command, provisioning, and the board read API."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse

from apps.access.models import MembershipPermission
from apps.access.tests.conftest import catalog, world  # noqa: F401
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, User
from apps.accounts.provisioning import provision_workspace
from apps.pipelines.defaults import (
    DEFAULT_BOARDS,
    INTAKE_BOARD_KEY,
    INTAKE_STAGE_KEY,
    ensure_default_boards,
    plan_default_boards,
)
from apps.pipelines.models import Board, Stage

pytestmark = pytest.mark.django_db

ALL_KEYS = [key for key, *_ in DEFAULT_BOARDS]
STAGE_COUNT = sum(len(stages) for *_, stages in DEFAULT_BOARDS)


def test_seeding_creates_every_default_board_and_stage_once():
    company = Company.objects.create(name="Alpha", slug="alpha")
    assert ensure_default_boards(company) == ALL_KEYS
    assert Board.objects.filter(company=company).count() == len(DEFAULT_BOARDS)
    assert Stage.objects.filter(company=company).count() == STAGE_COUNT
    assert ensure_default_boards(company) == []
    assert Stage.objects.filter(company=company).count() == STAGE_COUNT
    intake = Stage.objects.get(company=company, board__key=INTAKE_BOARD_KEY, key=INTAKE_STAGE_KEY)
    assert intake.position == 0 and intake.is_protected and intake.built_in


def test_spec_board_shape():
    company = Company.objects.create(name="Alpha", slug="alpha")
    ensure_default_boards(company)
    kinds = dict(Board.objects.filter(company=company).values_list("key", "kind"))
    assert kinds["active_leads"] == "sales" and kinds["under_contract"] == "operations"
    active = list(Stage.objects.filter(board__company=company, board__key="active_leads").order_by("position").values_list("name", flat=True))
    assert active == ["New Leads", "Discovery", "Contact Made", "Due Dilligence", "Offer Ready", "Offers Made",
                      "Under Contract, Pre Operation"]
    assert Stage.objects.filter(board__company=company, board__key="under_contract").count() == 15


def test_existing_board_is_never_changed_and_missing_board_is_added():
    company = Company.objects.create(name="Alpha", slug="alpha")
    ensure_default_boards(company)
    board = Board.objects.get(company=company, key="cold_leads")
    board.stages.filter(key="nurture").delete()
    Stage.objects.filter(board__company=company, board__key="closed").delete()
    Board.objects.filter(company=company, key="closed").delete()
    assert plan_default_boards(company) == ["closed"]
    assert ensure_default_boards(company) == ["closed"]
    assert not board.stages.filter(key="nurture").exists()


def test_customised_boards_and_stages_are_never_overwritten():
    company = Company.objects.create(name="Alpha", slug="alpha")
    ensure_default_boards(company)
    Board.objects.filter(company=company, key="active_leads").update(name="Hot Pipeline", position=9, is_active=False)
    Stage.objects.filter(company=company, board__key="active_leads", key="discovery").update(
        name="First Call", position=5, color="#ff0000", is_active=False)
    Stage.objects.create(company=company, board=Board.objects.get(company=company, key="active_leads"),
                         key="custom", name="Custom", position=8)
    snapshot = lambda: sorted(Stage.objects.filter(company=company).values_list(  # noqa: E731
        "board__key", "board__name", "board__position", "board__is_active", "key", "name", "position", "color", "is_active"))
    before = snapshot()
    assert ensure_default_boards(company) == []
    call_command("seed_default_boards", "--apply", stdout=StringIO())
    assert snapshot() == before


def test_companies_do_not_share_boards():
    c1 = Company.objects.create(name="Alpha", slug="alpha")
    c2 = Company.objects.create(name="Beta", slug="beta")
    ensure_default_boards(c1)
    assert plan_default_boards(c2) == ALL_KEYS


def test_provisioning_seeds_boards():
    owner = User.objects.create_user(email="owner@example.com", password="pw-12345!x")
    workspace = provision_workspace(owner, "Acme Homes")
    assert plan_default_boards(workspace.company) == []


def test_backfill_command_dry_run_then_apply():
    company = Company.objects.create(name="Alpha", slug="alpha")
    out = StringIO()
    call_command("seed_default_boards", stdout=out)
    assert "Dry run" in out.getvalue() and not Board.objects.filter(company=company).exists()
    out = StringIO()
    call_command("seed_default_boards", "--company", "alpha", "--apply", stdout=out)
    assert f"= {len(DEFAULT_BOARDS)} board(s) created" in out.getvalue()
    out = StringIO()
    call_command("seed_default_boards", "--apply", stdout=out)
    assert "nothing missing" in out.getvalue()


def test_backfill_unknown_company():
    from django.core.management.base import CommandError

    with pytest.raises(CommandError):
        call_command("seed_default_boards", "--company", "nope", stdout=StringIO())


# --- API -----------------------------------------------------------------------------------


@pytest.fixture
def boards(world):
    ensure_default_boards(world["c1"])
    ensure_default_boards(world["c2"])
    return world


def list_url(s, company="c1"):
    return reverse("board-list", kwargs={"company_id": s[company].pk})


def test_member_sees_both_kinds_with_ordered_stages(boards):
    res = jwt_client(boards["user"].user).get(list_url(boards))
    assert res.status_code == 200 and "no-store" in res["Cache-Control"]
    body = res.json()
    assert [b["kind"] for b in body] == ["operations"] * 3 + ["sales"] * 4
    active = next(b for b in body if b["key"] == "active_leads")
    assert [s["position"] for s in active["stages"]] == list(range(7))


def test_board_kind_follows_pipeline_permission(boards):
    s = boards
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["pipeline_operations.view"], effect="deny")
    body = jwt_client(s["user"].user).get(list_url(s)).json()
    assert {b["kind"] for b in body} == {"sales"}
    hidden = Board.objects.get(company=s["c1"], key="closed")
    res = jwt_client(s["user"].user).get(reverse("board-detail", kwargs={"company_id": s["c1"].pk, "board_id": hidden.pk}))
    assert res.status_code == 404 and res.json()["code"] == "board_not_found"


def test_boards_are_tenant_isolated(boards):
    s = boards
    foreign = Board.objects.get(company=s["c2"], key="active_leads")
    res = jwt_client(s["user"].user).get(reverse("board-detail", kwargs={"company_id": s["c1"].pk, "board_id": foreign.pk}))
    assert res.status_code == 404
    assert jwt_client(s["user"].user).get(list_url(s, "c2")).status_code == 404


def test_board_list_query_count_is_flat(boards, django_assert_max_num_queries):
    client = jwt_client(boards["admin"].user)
    with django_assert_max_num_queries(12):
        assert client.get(list_url(boards)).status_code == 200


def test_new_company_seeding_writes_everything_and_never_duplicates():
    from django.db import IntegrityError, transaction

    from apps.pipelines.defaults import seed_new_company_boards

    company = Company.objects.create(name="Alpha", slug="alpha")
    with transaction.atomic():
        assert seed_new_company_boards(company) == ALL_KEYS
    assert Stage.objects.filter(company=company).count() == STAGE_COUNT
    with pytest.raises(IntegrityError), transaction.atomic():
        seed_new_company_boards(company)  # a second copy is refused by (company, key)
    assert Board.objects.filter(company=company).count() == len(DEFAULT_BOARDS)
