"""
Stage D2.0: the Kanban board read contract. THE ONE PLACE that decides what a board shows.

Counts and cards both start from ``matching_leads``. It begins with ``scope.visible_leads`` (the
single visibility rule: company, own/all scope, never deleted), drops archived leads and applies
the board filters. Columns, tabs, the hand-off column and the header total are all computed from
that one queryset, so a count can never disagree with the cards behind it.

Evidence labels:
  LEO (owner-confirmed): a column count covers the whole matching column, not the loaded page;
  50 cards load at first, with an explicit "Load more"; counts follow search and filters; archived
  leads are not on boards and not counted; Newest first is the default sort; the Sales "Under
  Contract" column is a cross-board view of the Operations deals board, each card showing its
  current Operations stage; the tab count leaves the hand-off out and the header total includes
  it. Financial totals exist in LEO but there is no financial model here, so they are reported as
  unsupported, never as zero.
  Approved decisions: the hand-off needs ``pipeline_sales.view`` only (no separate permission
  code); leads held in Sales ``under_contract_pre_operation`` are NOT in the hand-off (they stay a
  regular Active Leads column) until LEO is verified.
  Implementation decisions (not verified LEO behaviour): the hand-off column sits on the Sales
  ``active_leads`` board and shows every stage of the Operations ``under_contract`` board;
  every board and stage is listed, so column counts always add up to the tab count (LEO has no
  inactive state for boards or stages: the models' internal ``is_active`` flag is not exposed here
  and does not hide anything);
  ``vendor`` and ``channel`` together mean "this channel OR this vendor" (LEO's single
  "Channel / Vendor" filter); a keyset cursor, signed and bound to the company, board, column,
  sort and filters.

Ordering. Newest first is ``created_at`` descending, then the lead ``number`` descending. The
number is unique per company, so the order is total and the keyset cursor never skips or repeats a
card when new leads arrive at the top of a column.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass

from django.core import signing
from django.db import models
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Value, When, Window
from django.db.models.functions import RowNumber
from django.utils.dateparse import parse_datetime

from apps.access.exceptions import AccessValidationError
from apps.contacts.models import ContactPoint
from apps.contacts.phones import normalize_phone
from apps.pipelines.models import Board, Stage
from apps.pipelines.services import visible_boards

from . import gates, move_forms, scope
from .models import LeadContact, LeadProperty, LeadTag

PAGE_SIZE = 50  # LEO: 50 cards load at first, then "Load more" (owner-confirmed); never reduced
NEWEST = "newest"
SORTS = {NEWEST: "Newest first"}  # D2.0: the only sort; pinned sorts are D2.3
ORDER = {NEWEST: ("-created_at", "-number")}

HANDOFF = "handoff"
HANDOFF_HOST = (Board.Kind.SALES, "active_leads")  # the Sales board that shows the hand-off column
HANDOFF_SOURCE = (Board.Kind.OPERATIONS, "under_contract")  # the Operations deals board

FILTER_PARAMS = ("q", "vendor", "channel", "tag", "temperature", "created_after", "created_before")
MULTI_PARAMS = ("vendor", "channel", "tag", "temperature")
MAX_VALUES = 20  # per repeatable filter
MAX_Q = 100
MAX_WORDS = 10
MAX_CURSOR = 512
TEMPERATURES = ("hot", "warm", "cold", "none")
CURSOR_SALT = "leads.board.cursor.v1"
_PHONEISH = re.compile(r"^\+?[\d\s().\-]+$")


def _invalid(message, code="invalid_filter"):
    return AccessValidationError(code, message)


# --- request parameters ----------------------------------------------------------------------


@dataclass(frozen=True)
class BoardFilters:
    q: str = ""
    vendors: tuple = ()
    channels: tuple = ()
    tags: tuple = ()
    temperatures: tuple = ()
    created_after: object = None  # aware datetime, inclusive
    created_before: object = None  # aware datetime, exclusive

    def fingerprint(self):
        """A short digest of the filters, so a cursor cannot be reused under other filters."""
        canonical = {
            "q": self.q,
            "vendor": sorted(str(v) for v in self.vendors),
            "channel": sorted(str(v) for v in self.channels),
            "tag": sorted(str(v) for v in self.tags),
            "temperature": sorted(self.temperatures),
            "created_after": self.created_after.isoformat() if self.created_after else None,
            "created_before": self.created_before.isoformat() if self.created_before else None,
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()[:32]


@dataclass(frozen=True)
class BoardParams:
    filters: BoardFilters
    sort: str
    cursor: str | None


def _ids(values, name):
    try:
        return tuple(sorted({uuid.UUID(raw) for raw in values}))
    except ValueError:
        raise _invalid(f"{name} must be an id.") from None


def _instant(params, name):
    raw = params.get(name)
    if raw in (None, ""):
        return None
    value = parse_datetime(raw)
    if value is None:
        raise _invalid(f"{name} must be an ISO 8601 date and time (encode a '+' offset as %2B).")
    if value.tzinfo is None:
        raise _invalid(f"{name} must include a time zone offset, for example Z or +00:00.")
    return value


def parse_params(params, *, cursor_allowed):
    """
    The board query string, strictly: an unknown or repeated parameter, a malformed value or an
    unsupported sort is a 400 (``invalid_filter`` / ``invalid_sort``), never silently ignored.
    """
    allowed = {*FILTER_PARAMS, "sort", *(("cursor",) if cursor_allowed else ())}
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise _invalid(f"Unsupported parameter(s): {', '.join(unknown)}.")
    for name in params:
        if name not in MULTI_PARAMS and len(params.getlist(name)) > 1:
            raise _invalid(f"{name} may be given once.")
    multi = {}
    for name in MULTI_PARAMS:
        values = [raw for raw in params.getlist(name) if raw != ""]
        if len(values) > MAX_VALUES:
            raise _invalid(f"At most {MAX_VALUES} {name} values.")
        multi[name] = values
    bad = sorted(set(multi["temperature"]) - set(TEMPERATURES))
    if bad:
        raise _invalid("temperature must be hot, warm, cold or none.")
    text = (params.get("q") or "").strip()
    if len(text) > MAX_Q:
        raise _invalid(f"q is limited to {MAX_Q} characters.")
    if len(text.split()) > MAX_WORDS:
        raise _invalid(f"q is limited to {MAX_WORDS} words.")
    after, before = _instant(params, "created_after"), _instant(params, "created_before")
    if after and before and after >= before:
        raise _invalid("created_after must be earlier than created_before.")
    sort = params.get("sort") or NEWEST
    if sort not in SORTS:
        raise _invalid(f"Unsupported sort. Supported: {', '.join(SORTS)}.", "invalid_sort")
    cursor = params.get("cursor") or None
    filters = BoardFilters(
        q=text, vendors=_ids(multi["vendor"], "vendor"), channels=_ids(multi["channel"], "channel"),
        tags=_ids(multi["tag"], "tag"), temperatures=tuple(sorted(set(multi["temperature"]))),
        created_after=after, created_before=before,
    )
    return BoardParams(filters=filters, sort=sort, cursor=cursor)


# --- the shared query --------------------------------------------------------------------------


def _search(text):
    """LEO's board search: name, address or phone (any person / property on the deal)."""
    name = Q()
    for word in text.split():
        name &= (
            Q(contact__first_name__icontains=word) | Q(contact__last_name__icontains=word)
            | Q(contact__company_name__icontains=word)
        )
    phone = Q(contact__points__value__icontains=text)
    normalized = normalize_phone(text)
    if normalized:
        phone |= Q(contact__points__normalized_value=normalized)
    digits = re.sub(r"\D", "", text)
    if _PHONEISH.match(text) and len(digits) >= 4:
        phone |= Q(contact__points__normalized_value__contains=digits)
    # One filter() per Exists, so each multi-valued join is a single join.
    by_name = LeadContact.objects.filter(Q(lead_id=OuterRef("pk")) & name)
    by_phone = LeadContact.objects.filter(
        Q(lead_id=OuterRef("pk")) & Q(contact__points__kind=ContactPoint.Kind.PHONE) & phone
    )
    by_address = LeadProperty.objects.filter(lead_id=OuterRef("pk"), property__street_address__icontains=text)
    return Q(Exists(by_name)) | Q(Exists(by_phone)) | Q(Exists(by_address))


def matching_leads(company_id, membership_id, lead_scope, filters):
    """
    THE shared board queryset: the member's visible leads (``scope.visible_leads``: this company
    only, own/all, never deleted), not archived, narrowed by ``filters``. Every count and every
    card of the board endpoints is taken from it.
    """
    leads = scope.visible_leads(company_id, membership_id, lead_scope).filter(archived_at__isnull=True)
    if filters.vendors and filters.channels:
        leads = leads.filter(Q(vendor_id__in=filters.vendors) | Q(channel_id__in=filters.channels))
    elif filters.vendors:
        leads = leads.filter(vendor_id__in=filters.vendors)
    elif filters.channels:
        leads = leads.filter(channel_id__in=filters.channels)
    if filters.tags:
        leads = leads.filter(Exists(LeadTag.objects.filter(lead_id=OuterRef("pk"), tag_id__in=filters.tags)))
    if filters.temperatures:
        leads = leads.filter(temperature__in=["" if t == "none" else t for t in filters.temperatures])
    if filters.created_after:
        leads = leads.filter(created_at__gte=filters.created_after)
    if filters.created_before:
        leads = leads.filter(created_at__lt=filters.created_before)
    if filters.q:
        leads = leads.filter(_search(filters.q))
    return leads


# --- the board -------------------------------------------------------------------------------


@dataclass
class BoardContext:
    company_id: uuid.UUID
    membership_id: uuid.UUID
    lead_scope: str
    board: Board
    stages: list
    handoff_board: Board | None
    params: BoardParams
    handoff_entry_stage: Stage | None = None  # the source board's first stage, where a hand-off lands

    def leads(self):
        return matching_leads(self.company_id, self.membership_id, self.lead_scope, self.params.filters)


def load_board(company_id, membership_id, effective, board_id, params):
    """
    The board, if the member may see it (``visible_boards``: Sales boards need
    ``pipeline_sales.view``, Operations boards ``pipeline_operations.view``); otherwise
    ``board_not_found`` (404), exactly like a board that does not exist.
    """
    board = visible_boards(company_id, effective).filter(pk=board_id).first()
    if board is None:
        raise AccessValidationError("board_not_found", "No such board.")
    handoff_board = None
    if (board.kind, board.key) == HANDOFF_HOST:
        # Approved: the hand-off needs pipeline_sales.view only, which seeing this board proves.
        kind, key = HANDOFF_SOURCE
        handoff_board = Board.objects.filter(company_id=company_id, kind=kind, key=key).first()
    # ONE stage query for this board and, on the hand-off host, the hand-off source board too.
    board_ids = [board.pk] + ([handoff_board.pk] if handoff_board else [])
    all_stages = list(Stage.objects.filter(board_id__in=board_ids).order_by("position", "name"))
    stages = [st for st in all_stages if st.board_id == board.pk]
    entry = next((st for st in all_stages if handoff_board and st.board_id == handoff_board.pk), None)
    return BoardContext(
        company_id, membership_id, scope.scope_of(effective), board, stages, handoff_board, params, entry,
    )


# --- the cursor -----------------------------------------------------------------------------


def encode_cursor(ctx, column, lead):
    payload = {
        "c": str(ctx.company_id), "b": str(ctx.board.pk), "col": column, "s": ctx.params.sort,
        "f": ctx.params.filters.fingerprint(), "k": [lead.created_at.isoformat(), lead.number],
    }
    return signing.dumps(payload, salt=CURSOR_SALT)


def decode_cursor(ctx, column, raw):
    """The (created_at, number) keyset position, or 400 ``invalid_cursor``."""
    bad = _invalid("The cursor is not valid for this column and these filters. Reload the column.", "invalid_cursor")
    if len(raw) > MAX_CURSOR:
        raise bad
    try:
        payload = signing.loads(raw, salt=CURSOR_SALT)
        expected = {
            "c": str(ctx.company_id), "b": str(ctx.board.pk), "col": column, "s": ctx.params.sort,
            "f": ctx.params.filters.fingerprint(),
        }
        if not isinstance(payload, dict) or any(payload.get(k) != v for k, v in expected.items()):
            raise bad
        created_raw, number = payload["k"]
        created = parse_datetime(created_raw)
        if created is None or created.tzinfo is None or not isinstance(number, int) or isinstance(number, bool):
            raise bad
    except (signing.BadSignature, ValueError, TypeError, KeyError):
        raise bad from None
    return created, number


def _after(created, number):
    return Q(created_at__lt=created) | Q(created_at=created, number__lt=number)


# --- reads ------------------------------------------------------------------------------------


def _column_key(ctx, lead):
    if ctx.handoff_board is not None and lead.board_id == ctx.handoff_board.pk:
        return HANDOFF
    return str(lead.stage_id)


def _page(ctx, column, rows):
    cards = rows[:PAGE_SIZE]
    has_more = len(rows) > PAGE_SIZE
    return cards, (encode_cursor(ctx, column, cards[-1]) if has_more else None)


def _column_gates(board, stage):
    """
    D2.2c-1 gate hints for one column, from ``gates.gate_into`` (no query). Informational only:
    the move service decides. ``move_gate``: moving here from another column of this board;
    ``entry_gate``: moving here from another board (the lead page's stage picker).
    """
    return {
        "move_gate": move_forms.hint(gates.gate_into(board.key, stage.key, cross_board=False)),
        "entry_gate": move_forms.hint(gates.gate_into(board.key, stage.key, cross_board=True)),
    }


def _handoff_gate(ctx):
    """
    D2.2c-1 hand-off hint, from ``gates.gate_into`` like every other hint (no query). A hand-off moves
    the lead from this board onto the source board's first stage ([LEO] "after the handoff the deal is
    in Operations, Under Contract"), so the hint is the gate of entering that stage from another
    board. There is no ``move_gate``: the hand-off column is not a stage of this board.
    """
    if ctx.handoff_entry_stage is None:
        return None
    return move_forms.hint(gates.gate_into(ctx.handoff_board.key, ctx.handoff_entry_stage.key, cross_board=True))


def overview(ctx, prepare):
    """
    Everything the board page needs in one response: tabs with counts, every column with its full
    count and first 50 cards, the hand-off column, the header total. Two aggregate / card queries
    plus the card prefetches, whatever the number of columns (``prepare`` adds them).
    """
    base = ctx.leads()
    tab_boards = list(
        Board.objects.filter(company_id=ctx.company_id, kind=ctx.board.kind).order_by("position", "name")
    )
    handoff_id = ctx.handoff_board.pk if ctx.handoff_board else None
    count_ids = [b.pk for b in tab_boards] + ([handoff_id] if handoff_id else [])

    # ONE grouped count: every (board, stage) of the tabs and of the hand-off source.
    grouped = base.filter(board_id__in=count_ids).values("board_id", "stage_id").annotate(n=Count("pk")).order_by()
    per_board, per_stage = {}, {}
    for row in grouped:
        per_board[row["board_id"]] = per_board.get(row["board_id"], 0) + row["n"]
        if row["board_id"] == ctx.board.pk:
            per_stage[row["stage_id"]] = row["n"]
    handoff_count = per_board.get(handoff_id, 0) if handoff_id else 0

    # ONE card query: the first PAGE_SIZE + 1 cards of every column (the extra one says "more").
    # Regular columns partition by stage; the hand-off source board is one partition.
    partition = Case(
        When(board_id=ctx.board.pk, then=F("stage_id")), default=Value(None), output_field=models.UUIDField(),
    )
    order = ORDER[ctx.params.sort]
    ranked = base.filter(board_id__in=[ctx.board.pk] + ([handoff_id] if handoff_id else [])).annotate(
        board_rank=Window(
            RowNumber(), partition_by=[F("board_id"), partition],
            order_by=[F(name.lstrip("-")).desc() if name.startswith("-") else F(name).asc() for name in order],
        )
    ).filter(board_rank__lte=PAGE_SIZE + 1)
    rows = {}
    for lead in prepare(ranked).order_by("board_id", "stage_id", *order):
        rows.setdefault(_column_key(ctx, lead), []).append(lead)
    for column in rows.values():  # order within a column is the sort order, whatever the grouping
        column.sort(key=lambda lead: (lead.created_at, lead.number), reverse=True)

    columns = []
    for stage in ctx.stages:
        cards, cursor = _page(ctx, str(stage.pk), rows.get(str(stage.pk), []))
        columns.append({
            "id": stage.pk, "key": stage.key, "name": stage.name, "color": stage.color, "position": stage.position,
            "count": per_stage.get(stage.pk, 0), "cards": cards, "next_cursor": cursor,
            **_column_gates(ctx.board, stage),
        })
    handoff = None
    if ctx.handoff_board is not None:
        cards, cursor = _page(ctx, HANDOFF, rows.get(HANDOFF, []))
        handoff = {
            "id": HANDOFF, "name": ctx.handoff_board.name, "source_board": ctx.handoff_board,
            "count": handoff_count, "cards": cards, "next_cursor": cursor,
            "entry_gate": _handoff_gate(ctx),
        }
    tabs = [
        {"id": b.pk, "key": b.key, "name": b.name, "kind": b.kind, "position": b.position, "count": per_board.get(b.pk, 0)}
        for b in tab_boards
    ]
    return {
        "board": ctx.board,
        "page_size": PAGE_SIZE,
        "sort": {"active": ctx.params.sort, "options": [{"key": k, "label": v} for k, v in SORTS.items()]},
        "header_total": per_board.get(ctx.board.pk, 0) + handoff_count,
        "tabs": tabs,
        "columns": columns,
        "handoff": handoff,
        "financials": {"supported": False},
    }


def column_page(ctx, column, prepare):
    """
    One page of one column (a stage of this board, or ``HANDOFF``), after ``params.cursor``.
    ``count`` is the whole filtered column, never the page.
    """
    base = ctx.leads()
    if column == HANDOFF:
        if ctx.handoff_board is None:
            raise AccessValidationError("column_not_found", "This board has no hand-off column.")
        leads = base.filter(board_id=ctx.handoff_board.pk)
    else:
        if not any(str(stage.pk) == column for stage in ctx.stages):
            raise AccessValidationError("stage_not_found", "No such stage on this board.")
        leads = base.filter(board_id=ctx.board.pk, stage_id=column)
    position = decode_cursor(ctx, column, ctx.params.cursor) if ctx.params.cursor else None
    count = leads.count()
    if position is not None:
        leads = leads.filter(_after(*position))
    rows = list(prepare(leads).order_by(*ORDER[ctx.params.sort])[: PAGE_SIZE + 1])
    cards, cursor = _page(ctx, column, rows)
    return {"board_id": ctx.board.pk, "column": column, "count": count, "cards": cards, "next_cursor": cursor}
