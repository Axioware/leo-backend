# Stage L1b-1 — Lead editing, stage moves, archive, soft delete and activity timeline (implemented, uncommitted)

Status: implemented and tested; not committed; no migration (none needed); nothing applied to
`leo_crm_dev`. PostgreSQL tests ran on `leo_crm_test` only. Builds on L1a (commit `1f867bb`); see
`stage-l1a-leads-contacts-properties-implementation-note.md`.

Evidence labels: **Spec** (stated in the LEO specification documents in `docs/`), **Spec [L]**
(recorded there as observed live), **Inferred**, **Decision** (implementation decision, not verified
LEO behaviour), **Unverified** (needs live LEO verification). No live LEO research was possible.

## 1. Files

| File | Change |
|---|---|
| `apps/leads/editing.py` | New. The mutation services: `update_lead`, `move_lead`, `archive_lead`, `unarchive_lead`, `delete_lead` |
| `apps/leads/gates.py` | New. The move-gate registry (the one place for stage-move requirements) |
| `apps/leads/timeline.py` | New. Activity timeline: `activity(lead)` (query) and `render(rows)` |
| `apps/leads/constants.py` | Five event kinds: `lead_updated`, `stage_changed`, `lead_archived`, `lead_unarchived`, `lead_deleted` |
| `apps/leads/serializers.py` | `LeadUpdateSerializer`, `LeadMoveSerializer`, `ExpectedVersionSerializer`, error and activity serializers |
| `apps/leads/views.py`, `urls.py` | PATCH / DELETE on the detail view; move, archive, unarchive and activity views |
| Tests | `tests/test_editing.py`, `test_move.py`, `test_timeline.py`, `tests/pg/test_pg_leads_editing.py` |

## 2. Endpoints (under `/api/v1/companies/{company_id}/leads/{lead_id}/`)

| Method and path | Permission | Body | Success |
|---|---|---|---|
| `PATCH ` | `leads.edit` | `expected_version` + any of `temperature`, the 7 money fields, `vendor`, `source` | 200, lead detail |
| `POST move/` | `leads.edit` | `expected_version`, `board`, `stage`, optional `reason` (≤200) | 200, lead detail |
| `POST archive/` | `leads.edit` | `expected_version` | 200, lead detail |
| `POST unarchive/` | `leads.edit` | `expected_version` | 200, lead detail |
| `DELETE ?expected_version=N` | `leads.delete` | none | 204 |
| `GET activity/` | `leads.view` | `?page=` | 200, paginated items (25 per page) |

JSON bodies only; unknown body fields are 400 `unknown_field`; a missing or invalid
`expected_version` is 400 `invalid_request`. Errors are `{"detail", "code"}` with
`Cache-Control: no-store`:

- 400: `invalid_request`, `unknown_field`, `vendor_inactive`, `source_inactive`,
  `source_vendor_mismatch`, `stage_not_on_board`, `stage_inactive`.
- 403: `not_authorized` and the standard permission failure; a suspended company is 403 first.
- 404: `lead_not_found` (unknown, out of scope, deleted or another company's), `board_not_found`,
  `stage_not_found`.
- 409: `version_conflict` with `current_version`; `pre_operation_hold_off` and
  `move_form_unavailable` with `gate: {key, requires}`.

Editable fields (Decision, limited to what L1a stores): `temperature` and the money figures
`asking_price`, `last_offer`, `arv`, `cash_mao`, `rehab_estimate`, `novation_mao`, `list_price`,
plus `vendor` / `source`. Never editable here: `number`, `board` / `stage` (only through move),
`created_by`, `version`, `archived_at`, `deleted_at`, `channel`. Contacts, properties, seats, tags and
notes are L1b-2 to L1b-5.

Vendor / source / channel (Decision, consistent with L1a creation): a newly chosen vendor or source
must be active; the source must belong to the lead's vendor (checked only when one of them is sent);
the channel is re-derived from the vendor only when the vendor actually changes, never on unrelated
edits (whether LEO's reports follow a vendor's later channel change is Unverified).

## 3. Permissions and scope

- Every mutation first checks its permission (`leads.edit`, or `leads.delete` for DELETE), then finds
  the lead through `scope.get_visible_lead`, the single visibility rule from L1a (own scope = holds a
  seat or is the creator). The scope rule, creator attribution and `created_by` are not changed.
- Read Only members cannot hold `leads.edit` / `leads.delete` (not read-only-safe in the registry).
  Users have `leads.edit` by default; `leads.delete` is Admin-only by default (registry defaults).
- `pipeline_sales.view` / `pipeline_operations.view` are not write permissions. They only decide which
  boards are valid move targets: a board of a kind the member cannot view is 404 `board_not_found`.
- No new permission code was added.

## 4. Versioning, locking and rollback

- Each mutation runs in one transaction: permission check → `SELECT … FOR NO KEY UPDATE OF` the lead
  row (through `get_visible_lead`) → compare `expected_version` under the lock → validate → write.
  A stale version is 409 `version_conflict` with the current version.
- The lead row is locked **without joins**. Found by the PostgreSQL race tests: with
  `select_related("board", "stage")`, a waiter queued behind a move re-checked the updated lead row
  against the old stage row (READ COMMITTED re-check) and got `lead_not_found` instead of
  `version_conflict`. The board and stage are now loaded after the lock.
- A real change increments `version` and writes its event (and, for a move, the stage-history row) in
  the same transaction. A no-op writes nothing and keeps the version: an edit with no actual change,
  a move to the current stage, archiving an archived lead, unarchiving an unarchived one.
- Every refusal raises before the first write; any failure after it rolls the whole transaction back
  (tested by forcing the event write to fail: lead, version and history unchanged).
- These operations write no phone number, so they take no `LeadCounter` lock (tested: a creation in
  the same company does not wait for a held edit). A future operation that writes a phone must take
  the counter lock before the lead lock (L1a order). Deadlock retry wraps each service.

## 5. Events and stage history

| Operation | Writes |
|---|---|
| Edit | `lead_updated`, `data.changes = {field: {"old", "new"}}` (ids and decimals as strings; the derived channel appears as `channel`) |
| Move | `LeadStageHistory` row (board = target board, from / to stage, reason, actor) + `stage_changed` event (`history`, from / to board and stage, `reason`); `stage_entered_at` = now |
| Archive / unarchive | `lead_archived` / `lead_unarchived` |
| Delete | `lead_deleted` |

All rows carry the actor (membership and source `api`). `LeadEvent` and `LeadStageHistory` stay
append-only (model guard and PostgreSQL triggers from L1a, unchanged).

## 6. Move gates

Spec ("Move gates"): "Stage moves can open a required form … admins can move some":

| Move to | Asks for (Spec) | Clone mapping | L1b-1 behaviour |
|---|---|---|---|
| Comping column | asking price, timeframe, underwriter | `active_leads/due_dilligence` (Inferred from the "Needs Comps hand-off" automation on Due Dilligence) | refused, `move_form_unavailable` |
| Offer Ready | comps, ARV, cash and novation figures, notes | `active_leads/offer_ready` | refused |
| Offers Made | deal type, offer amount | `active_leads/offers_made` | refused |
| Under Contract | deal type, contract price, projected fee, Operation rep, TC | entering the `under_contract` board from another board (Inferred) | refused |
| Cold | cold reason (Spec: "asked when moving to a cold board") | entering `cold_leads` from another board | refused |
| Dead | dead reason (Spec: "asked when a lead is marked Dead") | entering `dead_leads` from another board | refused |
| Cancelled | cancellation reason (Spec: "asked when a deal is moved to Cancelled") | `canceled_and_stuck/cancelled` | refused |
| Under Contract, Pre Operation | Spec [L]: "While Pre-Operation hold is off, moves into Under Contract, Pre Operation are refused" | `active_leads/under_contract_pre_operation` | refused, `pre_operation_hold_off` (the clone has no hold) |

- Nothing gated is silently allowed: each gated move is refused with the gate's requirements until its
  form can be recorded (deal type, comps, timeframe, contract figures, reason lists; underwriter,
  Operation rep and TC seats arrive with L1b-2). Enabling a gate later means implementing its form and
  marking it `supported` in `gates.py`; unrestricted moves are **not** claimed as LEO parity.
- Ungated moves (Decision, nothing in the Spec requires information): within and between Active Leads'
  other stages and On Market; between stages inside the cold, dead and Under Contract boards; into
  Canceled & Stuck stages other than Cancelled; into Closed.
- Bot / drip continuation on contact, cold and dead moves is not applicable yet (no bot or drip).
- **Unresolved**: whether the Under Contract board's own "Cancel" stage asks for a cancellation reason;
  whether moves inside the cold / dead boards ask again; which gates an admin has moved (gates are
  configured in Automations in LEO); whether "Agent Needed / Marketing" lookups matter (optional).

## 7. Archive and soft delete

- Archived leads (Decision) stay reachable through detail and activity, leave the default list
  (`archived=false`), appear with `archived=true` / `all`, and can still be edited and moved.
- Soft delete (Decision; LEO's delete semantics are Unverified): sets `deleted_at`, keeps every related
  row (contacts, contact points, properties, links, seats, history, events) and records
  `lead_deleted`. The lead then disappears from list, detail, search, filters, duplicate reporting,
  add-property and activity, through `scope`. (The L1a board endpoints carry no lead counts; board
  summaries arrive with L1b-5 and must use `scope` too.) Its phone no longer counts as a duplicate. A second
  delete is 404. **No restore in L1b-1.**

## 8. Activity timeline

- `GET activity/` returns `LeadEvent` rows **and** `LeadStageHistory` rows, combined in the database
  (`UNION ALL`), newest first by `created_at`, then `stage_history` before `event` at the same instant,
  then id descending: a total, stable order, so pages do not overlap.
- Item: `type` (`event` | `stage_history`), `id`, `kind` (event kind, or `stage_changed` /
  `stage_entered` for history), `created_at`, `source`, `actor` (`{membership_id, name}` or null),
  `data`. History items carry `board`, `from_stage`, `to_stage` (`{id, key, name}`) and `reason`.
- A creation or a move appears twice by design: as the stage-history record and as its event.
- A page costs a fixed number of queries (the union, plus stages, boards and actors it mentions);
  tested flat between 1 and 12 moves.
- Notes, calls, texts, tasks and appointments join the timeline when those modules exist.

## 9. Tests

- SQLite: `test_editing.py` (29), `test_move.py` (20), `test_timeline.py` (6): roles (Admin, User,
  Read Only, out of scope, other company, unknown ids), suspended company, stale / current versions,
  no-ops, event and history contents, rollback, invalid board / stage, every gate and the
  pre-operation refusal, archive behaviour in list and detail, deleted leads excluded everywhere,
  timeline ordering, tie-break, pagination and query count.
- PostgreSQL (`test_pg_leads_editing.py`, 8): two edits at the same version (one wins, the other
  `version_conflict`), move vs edit in both orders, two moves (one history row), edit waiting on a
  delete (`lead_not_found`, nothing written), two archives (one event), no counter lock taken, and
  the timeline union on PostgreSQL. Each race waits until PostgreSQL reports the waiter blocked on the
  `leads_lead` row; deadlock retry is off.
- Results (2026-12-24): full SQLite suite 3,014 passed, 574 skipped, 0 failed. PostgreSQL on
  `leo_crm_test` (127.0.0.1:5433, 18.6, OID 16689, 52 migrations, no migration applied): the new file
  passed in 32 of 33 sequential runs after a reboot. The one failure was a teardown error in the first,
  cold run, whose output was not kept. After that the file moved to the polling `settled()` helper used
  by the availability tests, and 10 more runs passed. Full PostgreSQL suite: 574 passed, 0 failed.
  Static checks clean: `check`, `makemigrations --check`, `spectacular --fail-on-warn`, `pip check`,
  `git diff --check`.

## 10. Remaining parity gaps and questions

- Gate forms (comping, offer, contract, cold / dead / cancellation reasons) and their reason lists.
- Pre-Operation hold setting; admin-moved gates; the UC board's "Cancel" stage.
- Lead restore after delete, and whether LEO deletes softly at all.
- Whether archived leads can be edited or moved in LEO.
- Editing fields not stored yet (L1b-2 onwards: contacts, properties, seats, tags, notes).
