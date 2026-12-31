# D2.2c-2 Phase 2: LeadGateRecord and gated workflow submission (implementation note)

Status: implemented and uncommitted. SQLite verified. PostgreSQL tests are written but have **not** been run. The migrations (`deal_settings.0003`, `leads.0005`) are written but **not** applied to any database.

Design: `docs/stage-d2-2c-2-gated-move-workflows-design.md`. Phase 1: `docs/stage-d2-2c-2-phase-1-deal-foundation-implementation-note.md`.

Evidence labels:
* [LEO]: confirmed in live LEO.
* [DOC]: from the specification documents.
* [OWNER]: an owner decision.
* [PROP]: a clone decision.
* [UNK]: not yet known.

## 1. Scope

Phase 2 lets a lead move into Cold Leads, Dead Leads, or Canceled & Stuck → Cancelled, but only together with that gate's form. Each such move leaves one append-only `LeadGateRecord`.

In scope:
* the record model and its migration;
* the option identity keys the record's composite foreign keys point at;
* an optional `form` and `request_id` on the existing move endpoint;
* server-side validation;
* company-scoped idempotency.

Out of scope:
* deals (no Deal is written, and Cancelled leaves an open deal untouched; that is Phase 5);
* seat assignment or Dispo/TC reassignment;
* handoff and the Under Contract gate;
* Pre-operation moves;
* Retail Listing fields;
* campaign and bot controls;
* the frontend.

The Phase 3 registry change (`supported=True` for the three gates) is included, as the request asked.

## 2. Gate registry and form-less moves (`apps/leads/gates.py`)

* `COLD`, `DEAD` and `CANCELLED` are `supported=True`. Under Contract and the Operations gates stay unsupported and are refused as before (`move_form_unavailable`), even when a form is sent.
* A move into a supported gate **without** a form gets 409 `move_form_required`, with gate `{key, supported: true, requires}`. The lead is not moved. [PROP]
* `MoveBlocked` gains a `show_supported` flag. `gate` may be null (see `gate_mismatch` below).

## 3. Models and migrations

### 3.1 `deal_settings.0003_option_identity_keys`

Two additive unique constraints. They exist so the record's composite keys have targets:
* `deal_settings_reason_id_kind_unique` on MoveReason `(company, id, kind)`;
* `deal_settings_creason_category_id_unique` on CancellationReason `(company, category, id)`.

Reverse drops both. There is no data effect.

### 3.2 `leads.0005_leadgaterecord`

Dependencies are minimal: `leads.0004`, `deals.0001`, `deal_settings.0003`, and the user model.

It adds two unique keys on existing tables, as composite-key targets:
* `leads_history_company_lead_id_unique` on LeadStageHistory `(company, lead, id)`;
* `leads_note_company_lead_id_unique` on LeadNote `(company, lead, id)`.

`LeadGateRecord` fields:

| Field | Notes |
|---|---|
| `company`, `lead` | |
| `history` | one-to-one with LeadStageHistory, PROTECT |
| `gate` | `cold`, `dead`, `cancelled` or `under_contract` |
| `move_reason`, `move_reason_kind` | |
| `cancellation_category`, `cancellation_reason` | |
| `option_key`, `option_label`, `category_key`, `category_label` | snapshots, so renames and disables never rewrite history |
| `note` | optional LeadNote; there is no second note model |
| `deal` | optional, unique; always null in this phase |
| `request_id`, `request_fingerprint` | the fingerprint is 64 hex characters |
| `source`, `actor`, `operator` | identity |
| `created_at` | |

Database constraints:
* `leads_gaterecord_gate_valid`.
* `leads_gaterecord_fields_by_gate`:
  * cold and dead need a reason whose kind equals the gate, and no cancellation fields or deal;
  * cancelled needs a category, and no move reason or deal;
  * under_contract needs a deal and nothing else.
* `leads_gaterecord_option_snapshot` and `leads_gaterecord_category_snapshot`: a non-empty snapshot exactly when its option is set.
* `leads_gaterecord_fingerprint_length`.
* The identity checks shared by every `_Identity` model.
* A partial unique index `leads_gaterecord_company_request_unique` on `(company_id, request_id) WHERE request_id IS NOT NULL`.
* Index `leads_gaterecord_lead_idx` on `(lead, created_at)`.

Eight composite foreign keys, added with RunSQL. They are immediate, MATCH SIMPLE and NO ACTION, so a null optional column is skipped:

| Key | Columns → target |
|---|---|
| `leads_gaterecord_company_lead_fk` | (company, lead) → lead |
| `leads_gaterecord_company_history_fk` | (company, lead, history) → stage history (the history row is this lead's) |
| `leads_gaterecord_company_note_fk` | (company, lead, note) → note (the note is this lead's) |
| `leads_gaterecord_company_reason_kind_fk` | (company, move_reason, move_reason_kind) → move reason (the kind matches the gate) |
| `leads_gaterecord_company_category_fk` | (company, category) → category |
| `leads_gaterecord_company_creason_fk` | (company, category, reason) → cancellation reason (the reason belongs to the category) |
| `leads_gaterecord_company_deal_fk` | (company, deal) → deal |
| `leads_gaterecord_company_actor_fk` | (company, actor) → membership |

Append-only enforcement:
* in the database: trigger `leads_leadgaterecord_append_only_trg` (BEFORE UPDATE OR DELETE). It reuses the existing `leads_append_only()` function, so no new function is added;
* in the model: `save()` refuses updates, `delete()` refuses, and the queryset is `_AppendOnlyQuerySet`;
* in `save()`: tenant checks on every relation, a same-lead check for history, note and deal, a reason-kind check and a reason-category check.

**Reverse guard.** The last forward operation is `RunPython(noop, refuse_while_rows_exist)`, so it runs first in reverse. Reversing `leads.0005` while any record exists raises `IrreversibleError` ("Cannot roll back leads.0005: N gate record(s) exist … Nothing was changed"). An empty table reverses cleanly.

## 4. API (`POST /api/v1/companies/{company_id}/leads/{lead_id}/move/`)

New optional body fields:
* `form`: an object;
* `request_id`: a UUID, allowed only together with a form; without one it gets 400 `invalid_request`.

`reason` must be empty when a form is sent (400 `reason_not_allowed`).

| Gate | Form fields |
|---|---|
| Cold | `gate`, `reason` |
| Dead | `gate`, `reason`, `note` (optional) |
| Cancelled | `gate`, `category`, `reason`, `note` |

Rules:
* **Cold:** an enabled cold reason, no note.
* **Dead:** an enabled dead reason. The optional note becomes a LeadNote.
* **Cancelled:**
  * an enabled category;
  * a reason is required when the category has enabled reasons, and refused (`not_allowed`) when it has none (Title Issues), so a null reason is allowed there;
  * the reason must be in the category (`option_wrong_category`) and enabled;
  * a reason with `requires_note` (Other) needs a note.
* Notes are trimmed. An empty note counts as none. The maximum is 10,000 characters.

Errors:

| Status | Code | When |
|---|---|---|
| 409 | `move_form_required` | supported gate, no form |
| 409 | `gate_mismatch` | the form's `gate` is not the server's gate (gate in the body); or the destination has no gate, or is the current stage (gate null) |
| 409 | `move_form_unavailable` | unsupported gate (unchanged) |
| 400 | `unknown_field` | keys outside the gate's field set |
| 400 | `move_form_invalid` | `fields: {name: [{code}]}`; codes `required`, `not_allowed`, `too_long`, `invalid`, `option_not_found`, `option_disabled`, `option_wrong_category` |
| 409 | `version_conflict` | stale `expected_version` (unchanged) |
| 409 | `request_id_conflict` | the request id was already used for a different lead, actor or payload |
| 403 | `not_authorized`, `company_suspended` | unchanged codes, now also re-checked under the company lock |
| 404 | `lead_not_found` | tenant isolation and visibility (unchanged) |

The `gate` claim is checked against the server's gate; the client never chooses the gate. [OWNER]

The `invalid` field code is new: it is used for malformed values, such as a non-string or a non-UUID. [PROP]

On success the response is the existing lead payload:
* a replay adds the header `Idempotent-Replay: true`;
* the `stage_changed` event carries `gate_record`;
* a move with a note also writes a `note_added` event.

## 5. Transaction order and idempotency (`apps/leads/editing.py`, `apps/leads/move_gates.py`)

A form selects the gated path. Without a form the plain path is unchanged: lead-only lock, and the same queries as before.

Gated path, in one atomic block:
1. Request-time `leads.edit` check, and the reason-empty check.
2. Company row `SELECT … FOR SHARE`. A suspended company is refused. The active membership is re-read and `get_effective` re-resolved; without `leads.edit` → `not_authorized`.
3. With a request id: `pg_advisory_xact_lock` on a 64-bit key from SHA-256 of (company, request id). Then the existing record is looked up:
   * the same lead, actor (source, membership, user) and fingerprint → replay: no lock on the lead and no writes; the lead is re-read through visibility (404 if it is no longer visible);
   * anything else → `request_id_conflict`.
4. Lead `FOR NO KEY UPDATE`, through visibility with the fresh permission set.
5. Version check, destination resolution, gate lookup, the unsupported refusal, the claim check, then form validation. Options are re-read inside the lock.
6. Writes happen only after all validation: the note (if any), then the history row, then the gate record, then the lead update, then the `stage_changed` event, then the `note_added` event.

Failure: any exception rolls the whole block back, so no partial note, record, history, lead update or event can survive.

Unique race: if two first submissions of one request id race past the advisory lock window (for example on SQLite), the partial unique index refuses the second. That call re-runs once and returns the replay or conflict. It re-runs only when the caller does not own the transaction.

The fingerprint is SHA-256 of canonical JSON of `{v, lead, board, stage, gate, form}`:
* UUIDs are canonicalised;
* the note is trimmed;
* `expected_version` is excluded;
* null and absent stay distinct. [PROP]

## 6. Tests

SQLite: `apps/leads/tests/test_move_gates.py`, 81 tests. They cover:
* every Cold, Dead and Cancelled rule;
* the protocol errors, permissions, tenancy and versions;
* under-lock re-checks;
* atomic rollback at each write;
* refusals that write nothing; no deal or seat written;
* append-only behaviour, snapshots and PROTECT;
* model rules;
* idempotency (replay, conflicts, fingerprint normalisation, the unique-race re-run);
* query caps: cold 29, cancelled 34 (plain move: 22);
* the OpenAPI schema.

The existing `test_move.py` and `test_move_forms.py` were updated for the now-supported gates.

PostgreSQL (written, **not run**): `apps/leads/tests/pg/test_pg_move_gates.py`, 34 tests. They cover:
* the shape of the 8 composite keys and their unique targets;
* the partial index and the trigger;
* foreign-key and check refusals;
* the append-only trigger and delete protection;
* rollback after a mid-move constraint failure;
* concurrency:
  * the same request at once (replay);
  * one request id on two leads (conflict);
  * a first request rolling back;
  * two gated moves on one lead;
  * gated against plain, in both orders;
  * an option disabled first or after;
  * a demotion first or after;
  * suspension;
  * option seeding;
  * gated against seat assignment, with no deadlock;
  * another company not waiting.

Pinned PostgreSQL tests updated (not run):

| File | Change |
|---|---|
| `test_pg_migrations.py` | 60 migrations, 57 tables, 14 `leads_` tables; new order assertions |
| `test_pg_rollback.py` | `accounts.0002` plan gains `leads.0005` and `deal_settings.0003`; gate table and trigger added |
| `test_pg_schema.py` | 8 raw keys, 5 checks, 4 uniques, 2 indexes, the trigger |
| `test_pg_leads_integrity.py` | the trigger list |
| `test_pg_leads_migrations.py` | plans, dependency test and snapshot filters; new `test_reverse_stops_at_leads_0005_while_a_gate_record_exists` |
| `test_pg_deals.py` | the `deals` reverse plan now starts with `leads.0005` |
| `test_pg_contact_migrations.py` | comments only |

Mutation checks (SQLite): all eight mutations were caught, and the sources were restored to their original hashes:
* no claim check;
* no `requires_note` rule;
* replay ignores the fingerprint;
* reason allowed without category reasons;
* no suspended re-check;
* no `leads.edit` re-check;
* disabled reason accepted;
* wrong-category reason accepted.

## 7. Unknowns and follow-ups

* [UNK] LEO's exact handling of a resubmitted gated move (the idempotency contract here is a clone decision).
* [UNK] Whether LEO's Cancelled move closes or cancels an open deal. Phase 5 decides this; nothing here touches deals.
* [PROP] A replay re-checks lead visibility, so a lead that is no longer visible answers 404 rather than the original payload.
* The PostgreSQL migration application and the PostgreSQL test run need separate authorization.
