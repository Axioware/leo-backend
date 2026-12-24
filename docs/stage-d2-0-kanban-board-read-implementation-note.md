# Stage D2.0 — Kanban Board Read Contract

Status: implemented and validated; not committed. Backend only: no frontend changes. Migration
`leads.0004_lead_board_live_idx` was applied to `leo_crm_test` only, by the approved PostgreSQL test
run. `leo_crm_dev` is untouched. Test evidence, including which runs came before and after the final
`is_active` correction, is in §11.

Evidence labels: **LEO-confirmed** (confirmed by the project owner or seen in the live LEO UI),
**Leo Chat** (said by LEO's built-in assistant but not observed), **Inferred**, **Decision** (our
implementation choice), **Unknown**.

## 1. Purpose and scope

D2.0 is the backend read contract for the Sales and Operations Kanban boards. One request draws a
whole board: tabs with counts, every column with its full count and first 50 cards, the Sales
"Under Contract" hand-off column, and the header total. "Load more" pages one column at a time.

In scope:
- three read endpoints;
- one shared query builder;
- signed keyset cursors;
- one partial index.

Out of scope: writes, frontend integration, and everything listed in §9. The generic
`GET leads/` list and its `LeadCardSerializer` are unchanged.

Code:

| File | Role |
|---|---|
| `apps/leads/board.py` | Query builder, parameter parsing, cursor, overview and column reads |
| `apps/leads/board_views.py` | The three endpoints |
| `apps/leads/board_serializers.py` | Response shapes |
| `apps/leads/urls.py` | Routes |
| `apps/leads/models.py` and `migrations/0004_lead_board_live_idx.py` | The index |
| `config/settings/base.py` | One `ENUM_NAME_OVERRIDES` entry, so the existing `BoardKindEnum` schema name is kept |

## 2. API

All three are under `/api/v1/companies/{company_id}/`, GET only, and need `leads.view`.

| Endpoint | Returns |
|---|---|
| `boards/{board_id}/view/` | The whole board (`BoardView`) |
| `boards/{board_id}/columns/{stage_id}/cards/` | One page of one stage column (`ColumnPage`) |
| `boards/{board_id}/columns/handoff/cards/` | One page of the hand-off column (`ColumnPage`) |

### Query parameters

Parameters are validated strictly. An unknown or repeated parameter, or a malformed value, is
**400 `invalid_filter`**. Nothing is silently ignored. Parameters not listed here (`owner`, `team`,
`deal_type`, `page`, `archived`, `board`, `stage` and so on) are refused.

| Parameter | Meaning |
|---|---|
| `q` | Name, address or phone (see §3). At most 100 characters and 10 words. |
| `vendor`, `channel` | Ids, repeatable. Given together they mean "this channel OR this vendor". |
| `tag` | Id, repeatable: ANY of the tags. |
| `temperature` | `hot`, `warm`, `cold` or `none`, repeatable. |
| `created_after` | ISO 8601 with a time zone offset; inclusive. |
| `created_before` | ISO 8601 with a time zone offset; exclusive. Must be later than `created_after`. |
| `sort` | `newest` only. Anything else is **400 `invalid_sort`**. |
| `cursor` | Column endpoints only. A `next_cursor` from an earlier response. |

Limits and encoding:
- Repeatable filters take at most 20 values each.
- A `+` in an offset must be sent as `%2B`.
- On the overview endpoint, `cursor` is refused like any other unknown parameter.

### `BoardView`

```json
{
  "board": {"id": "…", "key": "active_leads", "name": "Active Leads", "kind": "sales", "position": 0},
  "page_size": 50,
  "sort": {"active": "newest", "options": [{"key": "newest", "label": "Newest first"}]},
  "header_total": 9,
  "tabs": [{"id": "…", "key": "active_leads", "name": "Active Leads", "kind": "sales", "position": 0, "count": 6}],
  "columns": [{"id": "<stage id>", "key": "new_leads", "name": "New Leads", "color": "", "position": 0,
               "count": 51, "cards": ["…"], "next_cursor": "…"}],
  "handoff": {"id": "handoff", "name": "Under Contract",
              "source_board": {"id": "…", "key": "under_contract", "name": "Under Contract", "kind": "operations", "position": 0},
              "count": 3, "cards": ["…"], "next_cursor": null},
  "financials": {"supported": false}
}
```

- `handoff` is `null` on every board except Sales `active_leads`.
- Columns follow the board's stage order (`position`, then `name`).
- Tabs are every board of the same kind, in the same order.

### `ColumnPage`

`{"board_id", "column", "count", "cards", "next_cursor"}`
- `column` is the stage id, or `"handoff"`.
- `count` is always the whole filtered column, not the page.

### Cards

A card is the existing lead list card plus `version`, the `expected_version` a later move will send.
Fields: `id`, `number`, `name`, `phone`, `address`, `board`, `stage`, `stage_entered_at`,
`temperature`, `channel`, `vendor`, `source`, `seats`, `tags`, `asking_price`, `archived_at`,
`created_at`, `updated_at`, `version`.

### Responses carry no `is_active`

There is no `is_active` key anywhere in the board, tab or column responses. LEO has no inactive
state (§8). The internal model flag is not exposed and hides nothing.

### Errors

Errors use `{"detail", "code"}` with `Cache-Control: no-store`.

| Status | Codes |
|---|---|
| 400 | `invalid_filter`, `invalid_sort`, `invalid_cursor` |
| 401 | anonymous request |
| 403 | the standard permission failure (`leads.view`; suspended company, through the tenant layer) |
| 404 | not a member; `board_not_found`; `stage_not_found` (not a stage of this board); `column_not_found` (no hand-off on this board) |

## 3. Shared query builder and visibility

`board.matching_leads(company, membership, scope, filters)` is the only source of cards and counts.
It is built in this order:

1. **`scope.visible_leads`**: the existing single visibility rule. It limits to this company,
   applies the own/all `leads.scope`, and drops soft-deleted leads.
2. **Archived leads are dropped** (`archived_at IS NULL`). Owner-confirmed: archived leads are not
   on boards and not counted.
3. **Filters:**
   - vendor/channel, tag, temperature and the created range;
   - then search, which is an `Exists` match on any person on the deal by name (every word must
     match the same person's first, last or company name), on any property's street address, or
     on a phone number of any person (as typed, normalised, or 4+ digits inside the normalised
     number).

Notes:
- Search does not match email or the lead number. The generic `leads/` search still does.
- No visibility logic is repeated in the board code: own-scope members see only their own leads in
  columns, counts, the hand-off and search results.

## 4. Count semantics

One grouped query (`GROUP BY board, stage`) covers every board of the selected kind plus the
hand-off source board.

| Count | Definition |
|---|---|
| Column `count` | All matching leads in that stage of the selected board |
| Tab `count` | All matching leads on that board's own columns; never the hand-off |
| Hand-off `count` | All matching leads on the Operations `under_contract` board, all stages |
| `header_total` | The selected board's own count plus its hand-off count (just the board's count when it has no hand-off) |

There is no total across a whole board kind.

Every board and stage is listed, so column counts always add up to the tab count. That includes
rows whose internal `is_active` flag is false, which no endpoint can set today (**Decision**).
Counts follow search and filters (**LEO-confirmed**).

## 5. First-50 pagination and keyset cursors

- **Page size.** `PAGE_SIZE = 50` on every column (**LEO-confirmed**: 50 load first, then an
  explicit "Load more").
- **Overview query.** One card query fetches the first 51 cards of every column at once:
  `ROW_NUMBER() OVER (PARTITION BY board_id, <stage on the selected board, otherwise NULL>
  ORDER BY created_at DESC, number DESC) <= 51`. The hand-off source board is a single partition.
  The 51st row only signals that more exist.
- **Ordering.** Newest first is `created_at` DESC, then the lead `number` DESC. The number is
  unique per company, so the order is total. The window, the column query and the keyset filter
  all use this order, and a test asserts it in the generated SQL.
- **Column pages.** `created_at < c OR (created_at = c AND number < n)` after the cursor position,
  limit 51.
- **Cursor contents.** `django.core.signing` with the salt `leads.board.cursor.v1`. The payload
  carries:
  - company, board, column and sort;
  - a SHA-256 fingerprint of the normalised filters;
  - the position (`created_at` in ISO form, `number`).
- **Cursor validation.** Any of the following is **400 `invalid_cursor`**:
  - a bad signature;
  - more than 512 characters;
  - a payload that isn't a dict;
  - any binding that differs from the request;
  - a malformed position.
- **Not bound to the member.** Visibility is recomputed on every request, so a cursor carries no
  access.
- **Empty cursor.** An empty `cursor` means the first page.
- **Concurrent inserts.** New leads arriving between pages don't duplicate or skip cards that were
  already in the column (tested).

## 6. PostgreSQL partial index — `leads.0004_lead_board_live_idx`

```sql
CREATE INDEX "leads_lead_board_live_idx" ON "leads_lead"
  ("company_id", "board_id", "stage_id", "created_at" DESC, "number" DESC)
  WHERE ("archived_at" IS NULL AND "deleted_at" IS NULL);
-- reverse
DROP INDEX IF EXISTS "leads_lead_board_live_idx";
```

- **What it serves:** the grouped counts, the window query and the keyset pages.
- **Additive only:** no data changes.
- **Dependency:** `leads.0003_leadcontact_roles_side_label`.
- **Existing index kept:** `leads_lead_board_stage_idx`. It still serves archived and deleted
  leads, the `leads/` board and stage filters, and the composite stage foreign key.
- **Applied:** to `leo_crm_test` only, by the approved test run's normal Django test setup.
  After the run the database had 55 migrations, and the index was valid and ready. Its schema
  fingerprint matched the pre-run baseline once the new index is left out, and every row count
  was back to baseline except `django_migrations` (54 → 55).
- **Not applied:** to `leo_crm_dev`.

Pinned PostgreSQL migration tests were updated for `0004`:
- `test_pg_leads_migrations.py`: planned order, apply/unapply messages and applied lists.
- `test_pg_contact_migrations.py`: the two reverse-refusal tests now roll `0004` back first and
  restore the full schema afterwards.
- `test_pg_migrations.py`: count 54 → 55, plus an ordering assertion.
- `test_pg_rollback.py`: planned reverse order.

## 7. Permissions and company isolation

- **Tenant layer first:** non-members get 404, anonymous requests 401, a suspended company 403.
- **Lead visibility:** `leads.view` is required (403). Read Only members can read.
- **Which boards exist for the member:** `pipelines.services.visible_boards`. Sales boards need
  `pipeline_sales.view` and Operations boards `pipeline_operations.view`; otherwise the response
  is 404 `board_not_found`.
- **Hand-off permission:** the hand-off needs `pipeline_sales.view` only (**Decision**, approved).
  A member denied `pipeline_operations.view` still sees it. Lead scope still applies.
- **Company isolation:**
  - another company's board id is 404;
  - another company's stage id is 404 `stage_not_found`;
  - another company's cursor is 400.
- **Unchanged:** existing pipeline endpoints, the `Board`/`Stage` models, their `is_active`
  fields, and `move_lead`'s `stage_inactive` rule.

## 8. LEO behaviour vs claims and inferences

**LEO-confirmed:**
- **Counts:**
  - the column count is the whole matching column;
  - the tab count excludes the Under Contract hand-off and the header total includes it;
  - counts follow search and filters.
- **Pagination and sort:** 50 cards first, then "Load more"; Newest first is the default sort.
- **Search and archiving:** search covers name, address and phone; archived leads are excluded
  from boards and counts.
- **Hand-off:** Sales "Under Contract" is a cross-board view of the Operations deals board, and
  each card shows its current Operations stage.
- **Financials and pipelines:**
  - financial totals exist in LEO, but there is no financial model here;
  - boards and stages have no general inactive state;
  - they can be renamed, recoloured, reordered, and deleted subject to restrictions.
- **Automations:** Pre-dispo hold is a separate automation setting that can be switched off.
- **Operations columns:** they have a "Move to Canceled & Stuck" action.

**Leo Chat only (not observed):**
- with Pre-dispo hold off, an empty Pre Dispo column disappears;
- one holding deals stays visible and counted;
- new moves into it are blocked.

**Inferred:**
- "Channel / Vendor" is one filter, so given together they are OR'd.
- The clone's Operations `under_contract` board is LEO's "Deals" board.
- Operations parking is a move to the Canceled & Stuck board.

**Decisions:**
- the hand-off sits on Sales `active_leads` and covers every stage of `under_contract`;
- it needs only `pipeline_sales.view`;
- every board and stage is listed;
- `is_active` is not exposed;
- the search fields are as in §3;
- strict parameter validation;
- the cursor design.

**Pre Operation column, unchanged by D2.0:**
- `active_leads / under_contract_pre_operation` is a regular, counted Active Leads column, shown
  even when empty;
- it is not part of the hand-off;
- moves into it are still refused by `gates.py` (`pre_operation_hold_off`).

**Unknown:**
- what "empty" means for hiding the Pre Dispo column;
- whether filters reset paging in LEO;
- LEO's other sort options and labels;
- live updates when another user moves a card.

## 9. Deferred (not implemented)

- **Filters and sorts:**
  - owner, team and deal-type filters, and saved filters (private or team-shared);
  - sorts other than Newest first, and a pinned sort per user and board (D2.3).
- **Money:** financial totals (escrow, projected profit, revenue, profit). Only
  `{"supported": false}` is returned.
- **Pipeline features:**
  - a Pre-dispo hold setting and automation, including conditional hiding of the Pre Operation
    column;
  - Operations parking, a parked state, and "Move to Canceled & Stuck";
  - pipeline settings (rename, recolour, reorder, delete with restrictions) and any change to the
    `is_active` fields.
- **Performance:** `pg_trgm` search indexing (D2.5).
- **Frontend and behaviour:**
  - live updates;
  - drag-and-drop moves from the board (D2.2);
  - frontend integration (D2.1).

## 10. Known limitations

- **Count and card consistency.** Counts and cards come from separate statements (READ COMMITTED).
  A write landing between them can briefly make a count disagree with the cards. "Load more"
  stays correct, because it is decided from the card query's 51st row.
- **Leads moving between pages.** A lead moved, archived or deleted between page loads can be
  missed, or appear again in another column. That is inherent to cursor paging.
- **Search performance.** Search is an unindexed `icontains` over contacts, contact points and
  properties.
- **Search quirks:**
  - a query with 4+ digits also matches phone numbers containing those digits;
  - names on soft-deleted contacts are still matched, as in the existing `leads/` search.
- **Cursors:**
  - they don't expire;
  - rotating `SECRET_KEY` invalidates them, which returns a clean 400;
  - after changing filters or sort, a client must restart from the overview, because the old
    cursor is refused.
- **One sort only.** The keyset filter and the in-memory regrouping assume Newest first. A new sort
  must update both.
- **Response size.** Uncompressed. The SQLite measurement (§11) was taken before the `is_active`
  correction, which only made responses slightly smaller. Whether gzip is configured was not
  checked.
- **Test gaps:**
  - the suspended-company 403 is inherited from `CompanyAPIView` and not re-tested on these
    endpoints;
  - the own-scope query-count case runs with zero visible cards.

## 11. Tests

All runs used `leo_crm_test` or in-memory SQLite. None touched `leo_crm_dev`.

**`apps/leads/tests/test_board_api.py`** has 59 tests (58 before the correction, plus one added
with it). It covers:
- shape and unsupported financials;
- the hand-off location and pre-operation exclusion;
- every count rule;
- archived and deleted exclusion;
- company isolation;
- own and all scope, Read Only, the pipeline permissions, `leads.view` and anonymous access;
- search and every filter;
- refused parameters and sorts;
- long-column, tie and hand-off pagination;
- concurrent inserts;
- cursor tampering and reuse across columns, boards, companies, filters and sort;
- SQL ordering;
- flat query counts;
- worst-case response size;
- the OpenAPI schema.

### Before the `is_active` correction

The correction removed `is_active` from the D2.0 responses; it changed response fields only, not
queries.

| Run | Result |
|---|---|
| Full SQLite suite (in-memory, `--nomigrations`) | 3,304 passed / 622 skipped / 0 failed |
| PostgreSQL 18.6, `leo_crm_test`, 127.0.0.1:5433: `test_board_api.py` | 58 passed |
| PostgreSQL, same database: `test_pg_leads_migrations.py`, `test_pg_contact_migrations.py`, `test_pg_migrations.py`, `test_pg_rollback.py` | 33 passed |
| Mutation checks on `board.py` (file restored and hash-verified after each) | 12 / 12 caught |
| SQLite measurements | Operations overview, 15 × 51 rich leads: 750 cards, 611,120 bytes, 12 queries. Active Leads with a full hand-off: 323,736 bytes, 13 queries. Query counts were identical from 1 to 60+ leads per column. |

The 12 mutations broke: archived exclusion, scope, the `number` tie-break, the keyset tie-break,
the cursor's filter and company bindings, the pipeline permission, the header total, the tab count,
pre-operation in the hand-off, unknown parameters, and a page size of 25.

The PostgreSQL connections opened were only to `leo_crm_test:5433`, plus Django's lookup in the
`postgres` maintenance database on the same port.

### After the `is_active` correction

| Run | Result |
|---|---|
| SQLite: `test_board_api.py` (59), `test_move.py` (20), `apps/pipelines` (13) | **92 passed** |
| `manage.py check`, `makemigrations --check` | Clean |
| `spectacular --validate --fail-on-warn` | Passed. Only the `is_active` properties were removed from `BoardColumn`, `BoardTab` and `BoardRef`. |

**Not re-run after the correction:** the full SQLite suite, and the PostgreSQL board and migration
tests.

### OpenAPI

Against the committed HEAD, the schema change is additive:
- 3 new paths;
- 10 new components (`BoardCard`, `BoardColumn`, `BoardRef`, `BoardSort`, `BoardTab`, `BoardView`,
  `ColumnPage`, `Financials`, `HandoffColumn`, `SortOption`);
- no existing path or component changed.
