"""
Stage D2.0: the Kanban board read contract.

GET boards/{id}/view/ and the column endpoints: count semantics (tab, column, hand-off, header),
the shared visibility rule, pipeline permissions, archived / deleted exclusion, search and the
supported filters, keyset cursors (determinism, concurrent inserts, tampering and reuse), the
unsupported financials, flat query counts, worst-case response size and the OpenAPI schema.
"""

import datetime as dt
import json

import pytest
from django.core import signing
from django.db import connection
from django.db.models import Max
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from apps.access.models import MembershipPermission
from apps.contacts.models import Contact, ContactPoint
from apps.leads import board as board_mod
from apps.leads.models import Lead, LeadContact, LeadCounter, LeadProperty, LeadSeat, LeadTag, Property, Tag
from apps.pipelines.models import Board, Stage
from apps.sources.models import Channel, Vendor

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db

T0 = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)


# --- helpers ----------------------------------------------------------------------------------


def board_of(s, key, company="c1"):
    return Board.objects.get(company=s[company], key=key)


def stage_of(s, board_key, stage_key, company="c1"):
    return Stage.objects.get(company=s[company], board__key=board_key, key=stage_key)


def view_url(s, key, company="c1", board_company=None):
    b = board_of(s, key, board_company or company)
    return reverse("board-view", kwargs={"company_id": s[company].pk, "board_id": b.pk})


def column_url(s, board_key, stage_key, company="c1"):
    st = stage_of(s, board_key, stage_key, company)
    return reverse("board-column-cards", kwargs={"company_id": s[company].pk, "board_id": st.board_id, "stage_id": st.pk})


def handoff_url(s, board_key="active_leads", company="c1"):
    return reverse("board-handoff-cards", kwargs={"company_id": s[company].pk, "board_id": board_of(s, board_key, company).pk})


def make(s, board_key, stage_key, n=1, company="c1", created=None, step=None, **fields):
    """``n`` leads straight into a stage. ``created`` (and ``step`` between them) fix created_at."""
    st = stage_of(s, board_key, stage_key, company)
    co = s[company]
    top = Lead.objects.filter(company=co).aggregate(m=Max("number"))["m"] or 0
    leads = [
        Lead(company=co, number=top + i + 1, board_id=st.board_id, stage=st, stage_entered_at=timezone.now(), **fields)
        for i in range(n)
    ]
    Lead.objects.bulk_create(leads)
    LeadCounter.objects.update_or_create(company=co, defaults={"next_number": top + n + 1})
    if created is not None:
        for i, lead in enumerate(leads):
            at = created + (step or dt.timedelta(0)) * i
            Lead.objects.filter(pk=lead.pk).update(created_at=at)
            lead.created_at = at
    return leads


def put_on(lead_id, s, board_key, stage_key, company="c1"):
    st = stage_of(s, board_key, stage_key, company)
    Lead.objects.filter(pk=lead_id).update(board_id=st.board_id, stage_id=st.pk)


def get(s, who, url, params=None):
    res = api(s, who).get(url, params or {})
    return res


def ok(res):
    assert res.status_code == 200, res.content
    return res.json()


def column(body, key):
    return next(c for c in body["columns"] if c["key"] == key)


def card_ids(cards):
    return [c["id"] for c in cards]


def error(res, http, code):
    assert res.status_code == http, res.content
    assert res.json()["code"] == code, res.json()
    assert "no-store" in res["Cache-Control"]


# --- shape ------------------------------------------------------------------------------------


def test_overview_shape(crm):
    s = crm
    make(s, "active_leads", "new_leads", 2)
    res = get(s, "admin", view_url(s, "active_leads"))
    body = ok(res)
    assert "no-store" in res["Cache-Control"]
    assert set(body) == {"board", "page_size", "sort", "header_total", "tabs", "columns", "handoff", "financials"}
    assert body["board"]["key"] == "active_leads" and body["board"]["kind"] == "sales"
    assert body["page_size"] == 50
    assert body["sort"] == {"active": "newest", "options": [{"key": "newest", "label": "Newest first"}]}
    keys = list(Stage.objects.filter(board=board_of(s, "active_leads")).order_by("position").values_list("key", flat=True))
    assert [c["key"] for c in body["columns"]] == keys
    col = column(body, "new_leads")
    assert set(col) == {"id", "key", "name", "color", "position", "count", "cards", "next_cursor", "move_gate", "entry_gate"}
    assert set(body["board"]) == {"id", "key", "name", "kind", "position"}  # no inactive state is exposed (LEO has none)
    assert all(set(t) == {"id", "key", "name", "kind", "position", "count"} for t in body["tabs"])
    assert set(body["handoff"]["source_board"]) == {"id", "key", "name", "kind", "position"}
    card = col["cards"][0]
    assert card["version"] == 1 and {"id", "number", "board", "stage", "seats", "tags"} <= set(card)
    assert body["handoff"]["id"] == "handoff" and body["handoff"]["source_board"]["key"] == "under_contract"
    assert set(body["handoff"]) == {"id", "name", "source_board", "count", "cards", "next_cursor", "entry_gate"}


def test_financials_are_reported_unsupported_never_zero(crm):
    s = crm
    make(s, "under_contract", "under_contract", 3, asking_price=100000)
    for key in ("active_leads", "under_contract", "closed"):
        body = ok(get(s, "admin", view_url(s, key)))
        assert body["financials"] == {"supported": False}
        # No money total anywhere: not on the board, the columns, the tabs or the hand-off.
        containers = [body, *body["columns"], *body["tabs"], *([body["handoff"]] if body["handoff"] else [])]
        for item in containers:
            assert not {k for k in item if any(w in k for w in ("total", "profit", "revenue", "escrow", "sum"))} - {
                "header_total"
            }, item.keys()
        assert json.dumps(body["financials"]) == '{"supported": false}'


def test_handoff_only_on_sales_active_leads(crm):
    s = crm
    for key in ("on_market", "cold_leads", "dead_leads", "under_contract", "canceled_and_stuck", "closed"):
        assert ok(get(s, "admin", view_url(s, key)))["handoff"] is None, key
        error(get(s, "admin", handoff_url(s, key)), 404, "column_not_found")


# --- count semantics --------------------------------------------------------------------------


@pytest.fixture
def spread(crm):
    s = crm
    make(s, "active_leads", "new_leads", 3)
    make(s, "active_leads", "discovery", 2)
    make(s, "active_leads", "under_contract_pre_operation", 1)
    make(s, "on_market", Stage.objects.filter(board=board_of(s, "on_market")).first().key, 4)
    ops = list(Stage.objects.filter(board=board_of(s, "under_contract")).order_by("position"))
    s["uc_a"] = make(s, "under_contract", ops[0].key, 2)
    s["uc_b"] = make(s, "under_contract", ops[5].key, 1)
    s["ops_stage_b"] = ops[5]
    make(s, "closed", Stage.objects.filter(board=board_of(s, "closed")).first().key, 5)
    return s


def test_column_tab_handoff_and_header_counts_on_active_leads(spread):
    s = spread
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    assert column(body, "new_leads")["count"] == 3
    assert column(body, "discovery")["count"] == 2
    assert column(body, "under_contract_pre_operation")["count"] == 1  # a regular column, not the hand-off
    assert sum(c["count"] for c in body["columns"]) == 6
    tabs = {t["key"]: t["count"] for t in body["tabs"]}
    assert tabs == {"active_leads": 6, "on_market": 4, "cold_leads": 0, "dead_leads": 0}  # Sales boards only
    assert body["handoff"]["count"] == 3  # every stage of the Operations deals board
    assert body["header_total"] == 6 + 3  # this board plus its hand-off
    assert len(body["handoff"]["cards"]) == 3


def test_counts_on_a_board_without_handoff(spread):
    s = spread
    body = ok(get(s, "admin", view_url(s, "on_market")))
    assert body["header_total"] == 4 and body["handoff"] is None
    ops = ok(get(s, "admin", view_url(s, "under_contract")))
    assert {t["key"]: t["count"] for t in ops["tabs"]} == {"under_contract": 3, "canceled_and_stuck": 0, "closed": 5}
    assert ops["header_total"] == 3 and ops["handoff"] is None
    assert len(ops["columns"]) == 15


def test_handoff_cards_carry_their_operations_stage_and_exclude_pre_operation(spread):
    s = spread
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    cards = body["handoff"]["cards"]
    assert {c["board"]["key"] for c in cards} == {"under_contract"}
    by_id = {c["id"]: c for c in cards}
    lead_b = s["uc_b"][0]
    assert by_id[str(lead_b.pk)]["stage"] == {
        "id": str(s["ops_stage_b"].pk), "key": s["ops_stage_b"].key, "name": s["ops_stage_b"].name,
    }
    preop = Lead.objects.get(stage__key="under_contract_pre_operation", company=s["c1"])
    assert str(preop.pk) not in by_id
    assert str(preop.pk) in card_ids(column(body, "under_contract_pre_operation")["cards"])
    page = ok(get(s, "admin", handoff_url(s)))  # the hand-off column endpoint agrees
    assert page["count"] == 3 and set(card_ids(page["cards"])) == set(by_id)


def test_an_internally_inactive_board_or_stage_is_still_listed_and_counted(crm):
    """LEO has no inactive state: the internal flag neither hides a column or tab nor is exposed."""
    s = crm
    make(s, "active_leads", "discovery", 2)
    make(s, "cold_leads", "nurture", 1)
    Stage.objects.filter(company=s["c1"], board__key="active_leads", key="discovery").update(is_active=False)
    Board.objects.filter(company=s["c1"], key="cold_leads").update(is_active=False)
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    assert column(body, "discovery")["count"] == 2 and len(column(body, "discovery")["cards"]) == 2
    assert {t["key"]: t["count"] for t in body["tabs"]}["cold_leads"] == 1
    assert body["header_total"] == 2
    assert "is_active" not in json.dumps(body)


def test_column_counts_cover_the_whole_column_not_the_page(crm):
    s = crm
    make(s, "active_leads", "new_leads", 51)
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    col = column(body, "new_leads")
    assert col["count"] == 51 and len(col["cards"]) == 50 and col["next_cursor"]
    page = ok(get(s, "admin", column_url(s, "active_leads", "new_leads"), {"cursor": col["next_cursor"]}))
    assert page["count"] == 51 and len(page["cards"]) == 1 and page["next_cursor"] is None


# --- exclusion and isolation -------------------------------------------------------------------


def test_archived_and_deleted_leads_are_never_counted_or_listed(crm):
    s = crm
    live = make(s, "active_leads", "new_leads", 2)
    archived = make(s, "active_leads", "new_leads", 1, archived_at=timezone.now())
    deleted = make(s, "active_leads", "new_leads", 1, deleted_at=timezone.now())
    ho_archived = make(s, "under_contract", "under_contract", 1, archived_at=timezone.now())
    ho_deleted = make(s, "under_contract", "under_contract", 1, deleted_at=timezone.now())
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    col = column(body, "new_leads")
    assert col["count"] == 2 and set(card_ids(col["cards"])) == {str(x.pk) for x in live}
    assert body["handoff"]["count"] == 0 and body["handoff"]["cards"] == []
    assert body["header_total"] == 2
    assert {t["key"]: t["count"] for t in body["tabs"]}["active_leads"] == 2
    page = ok(get(s, "admin", column_url(s, "active_leads", "new_leads")))
    assert page["count"] == 2 and len(page["cards"]) == 2
    hidden = {str(x.pk) for x in (*archived, *deleted, *ho_archived, *ho_deleted)}
    assert hidden.isdisjoint(card_ids(ok(get(s, "admin", handoff_url(s)))["cards"]))
    assert hidden.isdisjoint(card_ids(page["cards"]))


def test_company_isolation(crm):
    s = crm
    make(s, "active_leads", "new_leads", 2)
    make(s, "active_leads", "new_leads", 7, company="c2")
    make(s, "under_contract", "under_contract", 4, company="c2")
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    assert column(body, "new_leads")["count"] == 2 and body["handoff"]["count"] == 0
    assert body["header_total"] == 2
    # c1's admin asking for c2's board under c1: not found. c2's member asking under c1: not a member.
    error(get(s, "admin", view_url(s, "active_leads", board_company="c2")), 404, "board_not_found")
    assert get(s, "other", view_url(s, "active_leads")).status_code == 404
    c2_stage = stage_of(s, "active_leads", "new_leads", "c2")
    url = reverse("board-column-cards", kwargs={
        "company_id": s["c1"].pk, "board_id": board_of(s, "active_leads").pk, "stage_id": c2_stage.pk,
    })
    error(get(s, "admin", url), 404, "stage_not_found")


def test_a_stage_of_another_board_is_not_a_column(crm):
    s = crm
    st = stage_of(s, "on_market", Stage.objects.filter(board=board_of(s, "on_market")).first().key)
    url = reverse("board-column-cards", kwargs={
        "company_id": s["c1"].pk, "board_id": board_of(s, "active_leads").pk, "stage_id": st.pk,
    })
    error(get(s, "admin", url), 404, "stage_not_found")


# --- visibility and permissions ---------------------------------------------------------------


@pytest.fixture
def owned(crm):
    s = crm
    s["mine"] = post_lead(s, "admin", first_name="Mine", assign_to=str(s["user"].pk)).json()
    s["theirs"] = post_lead(s, "admin", first_name="Theirs", assign_to=str(s["user2"].pk)).json()
    s["open"] = post_lead(s, "admin", first_name="Open").json()
    s["mine_deal"] = post_lead(s, "admin", first_name="MyDeal", assign_to=str(s["user"].pk)).json()
    s["their_deal"] = post_lead(s, "admin", first_name="TheirDeal", assign_to=str(s["user2"].pk)).json()
    for key in ("mine_deal", "their_deal"):
        put_on(s[key]["id"], s, "under_contract", "under_contract")
    s["intake"] = Lead.objects.get(pk=s["mine"]["id"]).stage.key
    return s


def test_own_scope_sees_only_its_leads_in_columns_counts_and_handoff(owned):
    s = owned
    body = ok(get(s, "user", view_url(s, "active_leads")))
    col = column(body, s["intake"])
    assert card_ids(col["cards"]) == [s["mine"]["id"]] and col["count"] == 1
    assert card_ids(body["handoff"]["cards"]) == [s["mine_deal"]["id"]] and body["handoff"]["count"] == 1
    assert body["header_total"] == 2
    assert {t["key"]: t["count"] for t in body["tabs"]}["active_leads"] == 1
    assert card_ids(ok(get(s, "user", handoff_url(s)))["cards"]) == [s["mine_deal"]["id"]]
    for q in ("Theirs", "Open", "TheirDeal"):  # search cannot reach outside the visible set
        found = ok(get(s, "user", view_url(s, "active_leads"), {"q": q}))
        assert found["header_total"] == 0, q


def test_all_scope_and_read_only_see_everything(owned):
    s = owned
    for who in ("admin", "ro"):
        body = ok(get(s, who, view_url(s, "active_leads")))
        assert column(body, s["intake"])["count"] == 3 and body["handoff"]["count"] == 2
        assert body["header_total"] == 5, who


def test_scope_override_to_all(owned):
    s = owned
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.scope"], effect="grant", value="all")
    assert ok(get(s, "user", view_url(s, "active_leads")))["header_total"] == 5


def test_sales_pipeline_permission_gates_sales_boards_and_the_handoff(owned):
    s = owned
    MembershipPermission.objects.create(membership=s["ro"], permission=s["catalog"]["pipeline_sales.view"], effect="deny")
    error(get(s, "ro", view_url(s, "active_leads")), 404, "board_not_found")
    error(get(s, "ro", handoff_url(s)), 404, "board_not_found")
    error(get(s, "ro", column_url(s, "active_leads", s["intake"])), 404, "board_not_found")
    ops = ok(get(s, "ro", view_url(s, "under_contract")))  # Operations stays visible
    assert ops["header_total"] == 2 and {t["kind"] for t in ops["tabs"]} == {"operations"}


def test_handoff_needs_only_the_sales_permission(owned):
    s = owned
    MembershipPermission.objects.create(membership=s["ro"], permission=s["catalog"]["pipeline_operations.view"], effect="deny")
    error(get(s, "ro", view_url(s, "under_contract")), 404, "board_not_found")
    body = ok(get(s, "ro", view_url(s, "active_leads")))  # approved: Sales permission alone shows the hand-off
    assert body["handoff"]["count"] == 2 and {t["kind"] for t in body["tabs"]} == {"sales"}


def test_leads_view_permission_is_required(owned):
    s = owned
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.view"], effect="deny")
    assert get(s, "user", view_url(s, "active_leads")).status_code == 403
    assert get(s, "user", handoff_url(s)).status_code == 403
    assert get(s, "user", column_url(s, "active_leads", s["intake"])).status_code == 403


def test_anonymous_is_refused(crm):
    from rest_framework.test import APIClient

    assert APIClient().get(view_url(crm, "active_leads")).status_code == 401


# --- search and filters -----------------------------------------------------------------------


@pytest.fixture
def people(crm):
    s = crm
    s["pat"] = post_lead(s, "admin", first_name="Pat", last_name="Quill", phone="(312) 555-0101",
                         street_address="17 Juniper Lane", email="pat@example.com").json()
    s["sam"] = post_lead(s, "admin", first_name="Sam", last_name="Rowe", phone="(415) 555-0199",
                         street_address="9 Birch Road").json()
    s["deal"] = post_lead(s, "admin", first_name="Dee", last_name="Quill", phone="(646) 555-0123",
                          street_address="40 Cedar Court").json()
    put_on(s["deal"]["id"], s, "under_contract", "under_contract")
    s["intake"] = Lead.objects.get(pk=s["pat"]["id"]).stage.key
    return s


def board_ids(s, params, who="admin"):
    body = ok(get(s, who, view_url(s, "active_leads"), params))
    ids = set()
    for col in body["columns"]:
        ids |= set(card_ids(col["cards"]))
        assert col["count"] == len(col["cards"])  # small data: the count is the cards behind it
    ids |= set(card_ids(body["handoff"]["cards"]))
    assert body["header_total"] == len(ids)
    return ids


def test_search_by_name_address_and_phone(people):
    s = people
    pat, sam, deal = s["pat"]["id"], s["sam"]["id"], s["deal"]["id"]
    assert board_ids(s, {"q": "pat"}) == {pat}
    assert board_ids(s, {"q": "quill"}) == {pat, deal}  # the hand-off is searched too
    assert board_ids(s, {"q": "Pat Quill"}) == {pat}  # every word must match the same person
    assert board_ids(s, {"q": "juniper"}) == {pat}
    assert board_ids(s, {"q": "9 Birch"}) == {sam}
    assert board_ids(s, {"q": "312.555.0101"}) == {pat}  # normalised
    assert board_ids(s, {"q": "5550199"}) == {sam}  # digits inside the number
    assert board_ids(s, {"q": "555-0123"}) == {deal}  # as typed
    assert board_ids(s, {"q": "pat@example.com"}) == set()  # email is not a board search field
    assert board_ids(s, {"q": "nobody"}) == set()


def test_filters_vendor_channel_tag_temperature(crm):
    s = crm
    ch2 = Channel.objects.create(company=s["c1"], name="Cold Calling")
    v2 = Vendor.objects.create(company=s["c1"], channel=ch2, name="Caller Co")
    v1, ch1 = s["c1_vendor"], s["c1_vendor"].channel
    a = make(s, "active_leads", "new_leads", 1, vendor=v1, channel=ch1, temperature="hot")[0]
    b = make(s, "active_leads", "discovery", 1, vendor=v2, channel=ch2, temperature="cold")[0]
    c = make(s, "under_contract", "under_contract", 1, temperature="")[0]
    tag = Tag.objects.create(company=s["c1"], name="Probate")
    other_tag = Tag.objects.create(company=s["c1"], name="Vacant")
    LeadTag.objects.create(company=s["c1"], lead=b, tag=tag)
    LeadTag.objects.create(company=s["c1"], lead=c, tag=other_tag)
    ids = lambda *leads: {str(x.pk) for x in leads}  # noqa: E731
    assert board_ids(s, {"vendor": str(v1.pk)}) == ids(a)
    assert board_ids(s, {"channel": str(ch2.pk)}) == ids(b)
    assert board_ids(s, {"vendor": [str(v1.pk), str(v2.pk)]}) == ids(a, b)
    assert board_ids(s, {"vendor": str(v1.pk), "channel": str(ch2.pk)}) == ids(a, b)  # channel OR vendor
    assert board_ids(s, {"tag": str(tag.pk)}) == ids(b)
    assert board_ids(s, {"tag": [str(tag.pk), str(other_tag.pk)]}) == ids(b, c)  # ANY
    assert board_ids(s, {"temperature": "hot"}) == ids(a)
    assert board_ids(s, {"temperature": ["cold", "none"]}) == ids(b, c)
    assert board_ids(s, {"temperature": "hot", "tag": str(tag.pk)}) == set()  # filters AND together


def test_created_range_inclusive_after_exclusive_before(crm):
    s = crm
    early = make(s, "active_leads", "new_leads", 1, created=T0)[0]
    mid = make(s, "active_leads", "new_leads", 1, created=T0 + dt.timedelta(days=1))[0]
    late = make(s, "under_contract", "under_contract", 1, created=T0 + dt.timedelta(days=2))[0]
    iso = lambda d: (T0 + dt.timedelta(days=d)).isoformat()  # noqa: E731
    assert board_ids(s, {"created_after": iso(1)}) == {str(mid.pk), str(late.pk)}
    assert board_ids(s, {"created_before": iso(1)}) == {str(early.pk)}
    assert board_ids(s, {"created_after": iso(0), "created_before": iso(2)}) == {str(early.pk), str(mid.pk)}
    assert board_ids(s, {"created_after": "2026-06-02T08:00:00-04:00"}) == {str(mid.pk), str(late.pk)}  # offset honoured


@pytest.mark.parametrize("params", [
    {"owner": "x"}, {"team": "x"}, {"deal_type": "cash"}, {"saved_filter": "x"}, {"board": "x"}, {"stage": "x"},
    {"archived": "all"}, {"page": "2"}, {"vendor": "nope"}, {"channel": "nope"}, {"tag": "nope"},
    {"temperature": "lukewarm"}, {"q": "x" * 101}, {"q": " ".join("w" * 11)},
    {"created_after": "yesterday"}, {"created_after": "2026-06-01T00:00:00"},
    {"created_after": "2026-06-02T00:00:00Z", "created_before": "2026-06-01T00:00:00Z"},
    {"q": ["a", "b"]}, {"cursor": "abc"}, {"tag": [f"00000000-0000-0000-0000-{i:012d}" for i in range(21)]},
])
def test_unsupported_or_malformed_parameters_are_refused(crm, params):
    error(get(crm, "admin", view_url(crm, "active_leads"), params), 400, "invalid_filter")


def test_unsupported_sorts_are_refused(crm):
    for sort in ("oldest", "updated", "open", "touch", "task", "temp", "manual"):
        error(get(crm, "admin", view_url(crm, "active_leads"), {"sort": sort}), 400, "invalid_sort")
        error(get(crm, "admin", column_url(crm, "active_leads", "new_leads"), {"sort": sort}), 400, "invalid_sort")
    assert ok(get(crm, "admin", view_url(crm, "active_leads"), {"sort": "newest"}))["sort"]["active"] == "newest"


def test_column_endpoints_refuse_unknown_parameters(crm):
    error(get(crm, "admin", column_url(crm, "active_leads", "new_leads"), {"owner": "x"}), 400, "invalid_filter")
    error(get(crm, "admin", handoff_url(crm), {"page": "2"}), 400, "invalid_filter")


# --- ordering and cursors ---------------------------------------------------------------------


def walk(s, url, first_cards, cursor, params=None, who="admin"):
    seen = list(first_cards)
    while cursor:
        page = ok(get(s, who, url, {**(params or {}), "cursor": cursor}))
        assert len(page["cards"]) <= 50
        seen += page["cards"]
        cursor = page["next_cursor"]
    return seen


def test_newest_first_pagination_through_a_long_column(crm):
    s = crm
    leads = make(s, "active_leads", "new_leads", 120, created=T0, step=dt.timedelta(minutes=1))
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    col = column(body, "new_leads")
    assert col["count"] == 120 and len(col["cards"]) == 50
    url = column_url(s, "active_leads", "new_leads")
    seen = walk(s, url, col["cards"], col["next_cursor"])
    expected = [str(x.pk) for x in sorted(leads, key=lambda x: x.created_at, reverse=True)]
    assert card_ids(seen) == expected  # every lead once, newest first
    first = ok(get(s, "admin", url))  # the column endpoint without a cursor is page 1
    assert card_ids(first["cards"]) == expected[:50] and first["count"] == 120


def test_ties_on_created_at_are_broken_by_lead_number(crm):
    s = crm
    leads = make(s, "active_leads", "new_leads", 75, created=T0)  # all the same instant
    col = column(ok(get(s, "admin", view_url(s, "active_leads"))), "new_leads")
    seen = walk(s, column_url(s, "active_leads", "new_leads"), col["cards"], col["next_cursor"])
    assert [c["number"] for c in seen] == sorted((x.number for x in leads), reverse=True)
    again = column(ok(get(s, "admin", view_url(s, "active_leads"))), "new_leads")
    assert card_ids(again["cards"]) == card_ids(col["cards"])  # deterministic


def test_every_card_query_orders_by_created_at_then_number(crm):
    """The tie-break is in the SQL itself, not left to an index's physical order."""
    s = crm
    make(s, "active_leads", "new_leads", 3, created=T0)
    make(s, "under_contract", "under_contract", 3, created=T0)
    for url in (view_url(s, "active_leads"), column_url(s, "active_leads", "new_leads"), handoff_url(s)):
        with CaptureQueriesContext(connection) as captured:
            ok(get(s, "admin", url))
        cards = [q["sql"] for q in captured.captured_queries if 'FROM "leads_lead"' in q["sql"] and "COUNT(" not in q["sql"]]
        assert cards, url
        for sql in cards:
            tail = sql.rsplit("ORDER BY", 1)[1] if "ROW_NUMBER" not in sql else sql.split("ORDER BY", 2)[1]
            assert '"created_at" DESC' in tail and '"number" DESC' in tail, (url, sql)


def test_handoff_pagination(crm):
    s = crm
    ops = list(Stage.objects.filter(board=board_of(s, "under_contract")).order_by("position"))
    made = []
    for i, st in enumerate(ops[:4]):
        made += make(s, "under_contract", st.key, 20, created=T0 + dt.timedelta(hours=i), step=dt.timedelta(seconds=1))
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    ho = body["handoff"]
    assert ho["count"] == 80 and len(ho["cards"]) == 50 and ho["next_cursor"]
    seen = walk(s, handoff_url(s), ho["cards"], ho["next_cursor"])
    assert card_ids(seen) == [str(x.pk) for x in sorted(made, key=lambda x: (x.created_at, x.number), reverse=True)]


def test_new_leads_arriving_between_pages_cause_no_duplicates_or_gaps(crm):
    s = crm
    original = make(s, "active_leads", "new_leads", 110, created=T0, step=dt.timedelta(seconds=1))
    col = column(ok(get(s, "admin", view_url(s, "active_leads"))), "new_leads")
    url = column_url(s, "active_leads", "new_leads")
    page2 = ok(get(s, "admin", url, {"cursor": col["next_cursor"]}))
    # Meanwhile five newer leads arrive at the top of the column, and one older one too.
    make(s, "active_leads", "new_leads", 5, created=T0 + dt.timedelta(days=1))
    make(s, "active_leads", "new_leads", 1, created=T0 - dt.timedelta(days=1))
    page3 = ok(get(s, "admin", url, {"cursor": page2["next_cursor"]}))
    seen = col["cards"] + page2["cards"] + page3["cards"]
    ids = card_ids(seen)
    assert len(ids) == len(set(ids))
    newest_first = [str(x.pk) for x in sorted(original, key=lambda x: x.created_at, reverse=True)]
    assert ids[:110] == newest_first  # no gaps, no repeats among the original leads
    assert page3["count"] == 116  # the count is always the whole current column
    assert len(ids) == 111 and page3["next_cursor"] is None  # the older arrival comes after the originals
    assert Lead.objects.get(pk=ids[110]).created_at == T0 - dt.timedelta(days=1)


@pytest.fixture
def paged(crm):
    s = crm
    make(s, "active_leads", "new_leads", 55, created=T0, step=dt.timedelta(seconds=1))
    make(s, "active_leads", "discovery", 55, created=T0, step=dt.timedelta(seconds=1))
    make(s, "under_contract", "under_contract", 55, created=T0, step=dt.timedelta(seconds=1))
    body = ok(get(s, "admin", view_url(s, "active_leads")))
    s["cur_new"] = column(body, "new_leads")["next_cursor"]
    s["cur_disc"] = column(body, "discovery")["next_cursor"]
    s["cur_ho"] = body["handoff"]["next_cursor"]
    return s


def test_cursor_reuse_across_columns_boards_filters_is_refused(paged):
    s = paged
    new_url, disc_url = column_url(s, "active_leads", "new_leads"), column_url(s, "active_leads", "discovery")
    error(get(s, "admin", disc_url, {"cursor": s["cur_new"]}), 400, "invalid_cursor")  # another column
    error(get(s, "admin", handoff_url(s), {"cursor": s["cur_new"]}), 400, "invalid_cursor")
    error(get(s, "admin", new_url, {"cursor": s["cur_ho"]}), 400, "invalid_cursor")
    error(get(s, "admin", new_url, {"cursor": s["cur_new"], "q": "x"}), 400, "invalid_cursor")  # other filters
    error(get(s, "admin", new_url, {"cursor": s["cur_new"], "temperature": "hot"}), 400, "invalid_cursor")
    # The same stage id reached through another board: refused as a stage of another board.
    st = stage_of(s, "active_leads", "new_leads")
    other_board = reverse("board-column-cards", kwargs={
        "company_id": s["c1"].pk, "board_id": board_of(s, "on_market").pk, "stage_id": st.pk,
    })
    error(get(s, "admin", other_board, {"cursor": s["cur_new"]}), 404, "stage_not_found")
    assert ok(get(s, "admin", new_url, {"cursor": s["cur_new"]}))["count"] == 55  # the right column accepts it


def test_cursor_reuse_across_boards_and_companies_is_refused(paged):
    s = paged
    ctx = board_mod.load_board(
        s["c1"].pk, s["admin"].pk, _effective(s["admin"]), board_of(s, "on_market").pk,
        board_mod.BoardParams(board_mod.BoardFilters(), "newest", None),
    )
    lead = Lead.objects.filter(company=s["c1"]).first()
    on_market_stage = str(Stage.objects.filter(board=board_of(s, "on_market")).first().pk)
    foreign_board = board_mod.encode_cursor(ctx, str(stage_of(s, "active_leads", "new_leads").pk), lead)
    error(get(s, "admin", column_url(s, "active_leads", "new_leads"), {"cursor": foreign_board}), 400, "invalid_cursor")
    assert board_mod.encode_cursor(ctx, on_market_stage, lead)  # (valid where it was made)
    # A cursor made in company c2 for its own board, presented to c1.
    MembershipPermission.objects.create(membership=s["other"], permission=s["catalog"]["leads.scope"], effect="grant", value="all")
    make(s, "active_leads", "new_leads", 55, company="c2")
    c2_cursor = column(ok(get(s, "other", view_url(s, "active_leads", company="c2"))), "new_leads")["next_cursor"]
    error(get(s, "admin", column_url(s, "active_leads", "new_leads"), {"cursor": c2_cursor}), 400, "invalid_cursor")


def _effective(membership):
    from apps.access.resolver import get_effective

    return get_effective(membership)


def test_tampered_or_garbage_cursors_are_refused(paged):
    s = paged
    url = column_url(s, "active_leads", "new_leads")
    good = s["cur_new"]
    payload, _, sig = good.rpartition(":")
    forged_payload = signing.dumps({"c": "x"}, salt=board_mod.CURSOR_SALT).rpartition(":")[0]
    bad = [
        "garbage", "", "a:b:c", good[:-1] + ("A" if good[-1] != "A" else "B"), forged_payload + ":" + sig,
        signing.dumps({"k": [T0.isoformat(), 1]}, salt="another-salt"), "x" * 600,
        signing.dumps({**signing.loads(good, salt=board_mod.CURSOR_SALT), "k": ["not a date", 1]},
                      salt=board_mod.CURSOR_SALT),
        signing.dumps({**signing.loads(good, salt=board_mod.CURSOR_SALT), "k": [T0.isoformat(), "1"]},
                      salt=board_mod.CURSOR_SALT),
        signing.dumps(["not", "a", "dict"], salt=board_mod.CURSOR_SALT),
        # Validly signed, but naming another company (or sort) than the request's: each binding counts.
        signing.dumps({**signing.loads(good, salt=board_mod.CURSOR_SALT), "c": str(s["c2"].pk)},
                      salt=board_mod.CURSOR_SALT),
        signing.dumps({**signing.loads(good, salt=board_mod.CURSOR_SALT), "s": "oldest"}, salt=board_mod.CURSOR_SALT),
    ]
    for cursor in bad:
        res = get(s, "admin", url, {"cursor": cursor})
        if cursor == "":
            assert res.status_code == 200  # empty means "first page"
            continue
        error(res, 400, "invalid_cursor")


def test_an_overview_cursor_is_never_accepted_on_the_overview(paged):
    error(get(paged, "admin", view_url(paged, "active_leads"), {"cursor": paged["cur_new"]}), 400, "invalid_filter")


def test_filtered_pagination_keeps_counts_and_cards_consistent(crm):
    s = crm
    hot = make(s, "active_leads", "new_leads", 70, created=T0, step=dt.timedelta(seconds=1), temperature="hot")
    make(s, "active_leads", "new_leads", 40, created=T0, step=dt.timedelta(seconds=1), temperature="cold")
    params = {"temperature": "hot"}
    col = column(ok(get(s, "admin", view_url(s, "active_leads"), params)), "new_leads")
    assert col["count"] == 70
    seen = walk(s, column_url(s, "active_leads", "new_leads"), col["cards"], col["next_cursor"], params)
    assert set(card_ids(seen)) == {str(x.pk) for x in hot} and len(seen) == 70


# --- efficiency -------------------------------------------------------------------------------


def seed_rich(s, board_key, per_stage, company="c1"):
    """``per_stage`` leads in every stage of the board, each with a person, phone, address, seat, tag."""
    co = s[company]
    tag = Tag.objects.get_or_create(company=co, name="Seeded")[0]
    leads = []
    for st in Stage.objects.filter(board=board_of(s, board_key, company)).order_by("position"):
        leads += make(s, board_key, st.key, per_stage, company=company)
    contacts = Contact.objects.bulk_create([Contact(company=co, first_name=f"First{i}", last_name=f"Last{i}")
                                            for i in range(len(leads))])
    ContactPoint.objects.bulk_create([ContactPoint(company=co, contact=c, kind="phone", value=f"(312) 555-{i:04d}",
                                                   is_primary=True) for i, c in enumerate(contacts)])
    LeadContact.objects.bulk_create([LeadContact(company=co, lead=x, contact=c, is_primary=True)
                                     for x, c in zip(leads, contacts, strict=True)])
    props = Property.objects.bulk_create([Property(company=co, street_address=f"{i} Oak Street", city="Chicago")
                                          for i in range(len(leads))])
    LeadProperty.objects.bulk_create([LeadProperty(company=co, lead=x, property=p, is_primary=True)
                                      for x, p in zip(leads, props, strict=True)])
    LeadSeat.objects.bulk_create([LeadSeat(company=co, lead=x, role="sales", membership=s["admin"]) for x in leads])
    LeadTag.objects.bulk_create([LeadTag(company=co, lead=x, tag=tag) for x in leads])
    return leads


def queries(s, who, url, params=None):
    with CaptureQueriesContext(connection) as captured:
        res = get(s, who, url, params)
    assert res.status_code == 200, res.content
    return len(captured.captured_queries), res


@pytest.mark.parametrize("who", ["admin", "user"])
def test_overview_query_count_is_flat(crm, who):
    s = crm
    url = view_url(s, "active_leads")
    seed_rich(s, "active_leads", 1)
    seed_rich(s, "under_contract", 1)
    small, _ = queries(s, who, url)
    seed_rich(s, "active_leads", 60)
    seed_rich(s, "under_contract", 10)
    large, res = queries(s, who, url, {"q": "Last", "temperature": ["hot", "none"]})
    assert large == small, (small, large)
    assert small <= 16, small


def test_column_query_count_is_flat(crm):
    s = crm
    url = column_url(s, "under_contract", "under_contract")
    seed_rich(s, "under_contract", 1)
    small, _ = queries(s, "admin", url)
    seed_rich(s, "under_contract", 120)
    large, res = queries(s, "admin", url)
    page2, _ = queries(s, "admin", url, {"cursor": res.json()["next_cursor"]})
    assert small == large == page2 and small <= 14, (small, large, page2)


def test_worst_case_operations_board_response(crm):
    """15 Operations columns, every one past a full page: 750 cards in one response, page size intact."""
    s = crm
    seed_rich(s, "under_contract", 51)
    count, res = queries(s, "admin", view_url(s, "under_contract"))
    body = res.json()
    assert len(body["columns"]) == 15
    assert all(c["count"] == 51 and len(c["cards"]) == 50 and c["next_cursor"] for c in body["columns"])
    assert sum(len(c["cards"]) for c in body["columns"]) == 750
    size = len(res.content)
    print(f"\nD2.0 worst case: operations overview {size} bytes, {count} queries, 750 cards")
    assert size < 2_500_000  # a budget, not a target: about 1.3 KB per rich card


def test_active_leads_with_full_handoff_response(crm):
    s = crm
    seed_rich(s, "active_leads", 51)
    seed_rich(s, "under_contract", 4)  # 60 hand-off leads
    count, res = queries(s, "admin", view_url(s, "active_leads"))
    body = res.json()
    assert sum(len(c["cards"]) for c in body["columns"]) == 50 * len(body["columns"])
    assert body["handoff"]["count"] == 60 and len(body["handoff"]["cards"]) == 50
    print(f"\nD2.0 active leads + hand-off: {len(res.content)} bytes, {count} queries")


# --- the schema -------------------------------------------------------------------------------


def test_the_schema_documents_the_board_endpoints():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    paths = schema["paths"]
    base = "/api/v1/companies/{company_id}/boards/{board_id}/"
    for path in (base + "view/", base + "columns/{stage_id}/cards/", base + "columns/handoff/cards/"):
        assert set(paths[path]) - {"parameters"} == {"get"}, path
        op = paths[path]["get"]
        assert {"200", "400", "403", "404"} <= set(op["responses"]), path
        names = {p["name"] for p in op["parameters"]}
        assert {"q", "vendor", "channel", "tag", "temperature", "created_after", "created_before", "sort"} <= names
        assert ("cursor" in names) == (not path.endswith("view/"))
    view = paths[base + "view/"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    props = schema["components"]["schemas"][view.rsplit("/", 1)[1]]["properties"]
    assert {"board", "tabs", "columns", "handoff", "header_total", "financials", "sort", "page_size"} == set(props)
    card = schema["components"]["schemas"]["BoardCard"]["properties"]
    assert "version" in card
