# Stage D2.2c-2 — Gated move workflow submissions: technical design (owner decisions incorporated; implemented, see the D2.2c implementation notes)

Status: **design only. Nothing in this document is implemented.**
* Baseline: `main` at `6de7788`, plus the uncommitted D2.2c-1 and D2.2c-1a work. Every gate is still unsupported; `gates.check` refuses every gated move.
* Revision 2: incorporates the owner decisions Q1–Q6 (section 1.1) and adds the Phase 1 plan (section 15).
* Revision 3: final architecture review (section 18). The lock order becomes company-first (section 8); idempotency gets a request-scoped advisory lock and an actor check (section 7); a cancelled record never links the deal (section 3.2).

Evidence labels:

| Label | Meaning |
|---|---|
| **[LEO]** | Directly observed in the live LEO interface, or confirmed by visible Settings / help text. |
| **[INF]** | Reported by Leo Chat, inferred from observed behaviour, or a generalisation not independently verified. |
| **[UNK]** | Established neither by direct observation nor by reliable supporting evidence. |
| **[CODE]** | Confirmed in this clone's source code (file references given). |
| **[PROP]** | A proposed implementation decision, not confirmed LEO behaviour. |
| **[OWNER]** | An approved owner decision (section 1.1). Authoritative for the clone; it is not LEO evidence. |
| **[DOC]** | Stated in the supplied specification documents. Supporting evidence, not live observation. |

---

## 1. Final approved architecture

### 1.1 Owner decisions (authoritative)

| # | Decision | Status |
|---|---|---|
| Q1 | A separate **Deal** model. A Lead may have several historical contract attempts. A Deal belongs to one Lead and one company. Deal type and financial fields are on Deal; Lead keeps its board and stage. At most one open Deal per Lead, enforced in the database. Historical Deals are preserved, never overwritten. The model can represent re-contracting, but no re-contracting transition is implemented until LEO behaviour is confirmed. Company-scoped **DealType**; special types (Retail Listing) are identified by stable internal keys, never by labels. | APPROVED |
| Q2 | An append-only **LeadGateRecord**, one-to-one with its LeadStageHistory row. It snapshots option keys and labels, links the Deal to its originating hand-off record, points move notes at existing LeadNote rows, and supports request idempotency. Records are never overwritten or deleted. | APPROVED |
| Q3 | Replacing an existing Dispo or TC holder during a hand-off. | DEFERRED (LEO behaviour [UNK]) |
| Q4 | A Sales-only hand-off exemption from Operations board visibility. | DEFERRED; existing checks stay |
| Q5 | Server-side validation of the [INF] requiredness rules (section 9), with stable machine-readable codes and no invented wording. | APPROVED, with the evidence qualification |
| Q6 | Separate fields `contract_price`, `listed_at`, `projected_fee`, `scheduled_closing_date`, `contract_sent_on`, `listing_agreement_sent_on`. Retail Listing's stable DealType key decides which apply; contract fields never hold listing values. | APPROVED |

### 1.2 Architecture summary
1. **One move endpoint.** `POST …/leads/{lead_id}/move/` gains an optional `form` (and `request_id`).
   * The server computes the gate from the destination (`gates.gate_for`, the one rule [CODE]) and validates the form against that gate.
   * Responses are `409 move_form_required` (supported gate, no form) and `409 gate_mismatch` (wrong form) [PROP].
2. **Configuration** in `apps/deal_settings`: the existing reason tables, plus a new `DealType`.
3. **Transactions** in a new app, `apps/deals`: `Deal`.
4. **Move evidence** in `apps/leads`: `LeadGateRecord` (Phase 2, a new migration appended to the leads chain).
5. **One transaction per submission.** All validation happens before the first write. A refusal or failure rolls everything back, leaving the lead, its version and every related table unchanged.
6. **Response:** always `LeadDetail` (existing [CODE]). Once deals exist, `LeadDetail` gains an additive, nullable `current_deal` summary.
7. **Seats:** a new, narrow `seats.HANDOFF` context for **initial** Dispo and TC assignment only (Q3). The seat endpoints keep Admin-only management [CODE].
8. **Pre-operation hold** stays refused (`pre_operation_hold_off`) [CODE].

### 1.3 Conflicts found during source inspection
**None with the approved decisions.** Two facts shape the plan:

* **F1** [CODE]: `LeadNote` and `LeadStageHistory` have no `(company, lead, id)` or `(company, id)` unique constraint (`apps/leads/models.py`; `leads.0001`). A composite foreign key from `LeadGateRecord` to them needs one.
  * Smallest additive change: a unique `(company, lead, id)` on each, in the same Phase 2 migration (section 3.2).
* **F2** [CODE]: `deals_deal` must reference `leads_lead`, so `deals.0001` depends on `leads.0001_initial`.
  * `migrate leads zero` will then reverse `deals.0001` first.
  * This changes the pinned plan in `apps/leads/tests/pg/test_pg_leads_migrations.py` and the `accounts.0002` plan in `apps/access/tests/pg/test_pg_rollback.py` (section 15.6).
  * Depending on `leads.0001` (not `0004`) keeps the later leads reversals (`test_pg_contact_migrations.py`) unaffected.

---

## 2. LEO-confirmed workflow behaviour (unchanged from revision 1, labels corrected)

* **Cold** ("Move to Unresponsive"):
  * reasons Low equity, Price too high, Not ready [LEO]; no note [LEO];
  * campaign and "Let the bot answer" visible [LEO], deferred in the clone;
  * reason required [INF]; automatic and bulk moves into Cold [INF].
* **Dead** ("Move to Dead"):
  * 18 reasons, Contract Cancelled last [LEO]; optional note [LEO];
  * Net/Excluded settings, not Disable [LEO];
  * reason required [INF]; automatic moves into Sold / Not Selling use the column's reason [INF];
  * plain Dead automation [UNK]; re-engagement value [UNK].
* **Cancelled** ("Move to Cancelled"):
  * category then reason [LEO]; Disable on categories and reasons [LEO];
  * Seller Issues' combined reason [LEO]; Title Issues has no reason step [LEO];
  * a category change clears reason and note [LEO]; Move lead stays enabled while incomplete [LEO];
  * category required, reason required when present, Other requires a note: [INF] ([DOC] states the note rule);
  * disabled options hidden and kept on old leads [INF].
* **Under Contract hand-off:**
  * fields [LEO]: deal type; contract price (Retail Listing: "Listed at"); projected fee; optional scheduled closing date; Dispo; TC; optional notes; "Contract sent on" (Retail Listing: "Listing agreement sent on");
  * afterwards the deal is in Operations, Under Contract, and still in the Sales hand-off column [LEO];
  * the specification's gate asks for "Deal type, contract price, projected fee, Operation rep, TC" [DOC];
  * deal types: built-in (disable only) Novation, Cash, Creative, Wholetail, Fix and Flip, Buy and Hold, JV; custom (removable); "Disable hides from the dropdown without changing existing deals" [DOC];
  * field requiredness [UNK]; Retail Listing's built-in status [UNK].
* **Pre-operation hold:** refused while off [LEO]; its prompt when on [UNK].

---

## 3. Data model

### 3.1 `DealType` and `Deal`

**`DealType`** (`apps/deal_settings/models.py`, migration `deal_settings.0002_dealtype`) [OWNER][PROP]:

| Column | Definition |
|---|---|
| `id` | UUID (UUIDModel) |
| `company` | FK accounts.Company PROTECT |
| `key` | Slug 64, stable, never changes |
| `label` | 100, trimmed, non-empty |
| `position` | Positive integer |
| `is_builtin` | Boolean |
| `is_enabled` | Boolean, default true (LEO Disable [DOC]) |
| `removed_at` | Nullable timestamp (custom types only, section 3.1.2) |
| `created_at`, `updated_at` | TimeStampedModel |

Constraints:
* unique `(company, key)`;
* unique `(company, id)`;
* unique `(company, id, key)` (the target of Deal's key-carrying composite FK);
* key non-empty; label trimmed;
* check `NOT (is_builtin AND removed_at IS NOT NULL)` (built-ins can only be disabled [DOC]).

Index: `(company, position)`.

**Stable special keys** [OWNER]: `deal_settings.deal_types.RETAIL_LISTING = "retail_listing"`. Behaviour is keyed on it, never on the label.

**`Deal`** (`apps/deals/models.py`, migration `deals.0001_initial`) [OWNER][PROP]:

| Column | Definition |
|---|---|
| `id` | UUID |
| `company` | FK Company PROTECT |
| `lead` | FK leads.Lead PROTECT (related_name `deals`) |
| `deal_type` | FK deal_settings.DealType PROTECT |
| `deal_type_key` | Slug 64, a copy of the type's key, carried by the composite FK (below) |
| `status` | `open` / `cancelled` / `closed` |
| `contract_price` | NUMERIC(14,2) ≥ 0, nullable |
| `listed_at` | NUMERIC(14,2) ≥ 0, nullable |
| `projected_fee` | NUMERIC(14,2) ≥ 0, nullable |
| `scheduled_closing_date` | Nullable date |
| `contract_sent_on` | Nullable date |
| `listing_agreement_sent_on` | Nullable date |
| `opened_at` | Timestamp |
| `opened_by` | FK CompanyMembership PROTECT, nullable (system / Django admin) |
| `cancelled_at`, `closed_at` | Nullable timestamps |
| `version` | Positive integer, default 1 (for later deal edits) |
| `created_at`, `updated_at` | TimeStampedModel |

Constraints and keys:
* unique `(company, id)` (target for `LeadGateRecord`'s composite FK);
* composite FK `(company_id, lead_id) → leads_lead(company_id, id)` (`leads_lead_company_id_unique` exists [CODE]);
* composite FK `(company_id, deal_type_id, deal_type_key) → deal_settings_dealtype(company_id, id, key)`, ON UPDATE NO ACTION: the copied key always equals the type's key, and a referenced type's key cannot change;
* composite FK `(company_id, opened_by_id) → accounts_companymembership(company_id, id)` (`accounts_membership_company_id_unique` exists [CODE]);
* **status consistency:**
  * `open` ⇒ `cancelled_at IS NULL AND closed_at IS NULL`;
  * `cancelled` ⇒ `cancelled_at IS NOT NULL AND closed_at IS NULL`;
  * `closed` ⇒ `closed_at IS NOT NULL AND cancelled_at IS NULL`;
* **field applicability** (Q6, section 5): `deal_type_key = 'retail_listing'` ⇒ `contract_price IS NULL AND contract_sent_on IS NULL`; otherwise `listed_at IS NULL AND listing_agreement_sent_on IS NULL`;
* non-negative amounts;
* **one open deal per lead:** partial unique `(lead)` WHERE `status = 'open'` (section 3.1.1).

Indexes: `(company, lead, opened_at)`; `(company, status)`.

Further rules:
* `save()` runs `check_same_company(self, "lead", "deal_type", "opened_by")` and sets `deal_type_key` from `deal_type`.
* **Preservation (PostgreSQL trigger `deals_deal_guard`):**
  * DELETE refused;
  * once `status` is `cancelled` or `closed`, an UPDATE may not change `status`, `lead_id`, `company_id`, `deal_type_id` or `deal_type_key`;
  * `lead_id` and `company_id` never change.
  * Mirrored by an ORM guard (a queryset `delete` that raises).
  * TRUNCATE, which the test flush uses, does not fire row triggers, as with `leads_append_only` [CODE].

#### 3.1.1 Open versus closed/cancelled, and the PostgreSQL partial unique index
* `status` is the single source of truth; timestamps must agree (check above). There are no "reopen" transitions.
* **Re-contracting boundary** [OWNER]: a new contract attempt would be a **new** `Deal` row after the previous one is `cancelled`, which the partial index allows. No service creates a second deal for a lead in D2.2c-2. The hand-off service refuses a lead with any earlier deal with `409 recontract_not_supported` until LEO behaviour is confirmed (research R6).
* PostgreSQL implementation: `CREATE UNIQUE INDEX deals_deal_one_open_per_lead ON deals_deal (lead_id) WHERE status = 'open'` (Django `UniqueConstraint(fields=["lead"], condition=Q(status="open"))`).
  * Only open rows are indexed. Any number of cancelled or closed rows per lead are allowed, and none of them blocks a new open one.
  * **Concurrent inserts:** a second open insert for the same lead waits on the first transaction's uncommitted index entry. If the first commits, the second fails with `unique_violation` (SQLSTATE 23505); if the first rolls back, the second succeeds.
  * In the service both run under the lead row lock, so the index is a backstop that should never fire. The service maps a 23505 on this constraint to `409 deal_already_open`, defensively.
  * Not deferrable: checked per statement.
  * Moving a deal from `open` to `cancelled` removes it from the index immediately.
  * SQLite supports partial unique indexes, so the SQLite suite exercises it too, without the concurrency.

#### 3.1.2 DealType deletion: soft only
* **Built-in types: disable only** (`is_enabled = false`) [DOC]. Removal is refused by the check constraint.
* **Custom types: "Remove"** [DOC] is a **soft removal** (`removed_at`), never a row delete [PROP]:
  * `Deal.deal_type` is PROTECT, so a referenced type can never be deleted;
  * a removed type disappears from the dropdown and the settings list, and existing deals keep it and still show its label;
  * a disabled type is hidden from the dropdown only [DOC].
  * Hard deletion of an unreferenced custom type adds a second path for little value, so it is not proposed.
  * What LEO shows for a deal whose type was removed: [UNK] (R9).
* Phase 1 adds no settings API; this is the model rule the later settings UI uses.

### 3.2 `LeadGateRecord` and `LeadNote` (Phase 2, `leads.0005`) [OWNER][PROP]

| Column | Definition |
|---|---|
| `company`, `lead` | Composite FK to `leads_lead(company_id, id)` |
| `history` | One-to-one FK to `LeadStageHistory`, unique; composite FK `(company_id, lead_id, history_id) → leads_leadstagehistory(company_id, lead_id, id)` |
| `gate` | `cold` / `dead` / `cancelled` / `under_contract` |
| `move_reason`, `move_reason_kind` | Nullable FK; composite FK `(company_id, move_reason_id, move_reason_kind) → deal_settings_movereason(company_id, id, kind)` (needs a unique `(company, id, kind)` on MoveReason: additive, `deal_settings.0003`) |
| `cancellation_category`, `cancellation_reason` | Nullable FKs; composite FKs; the reason's category must equal the record's category: composite FK `(company_id, cancellation_category_id, cancellation_reason_id) → deal_settings_cancellationreason(company_id, category_id, id)` (needs unique `(company, category, id)`: additive, `deal_settings.0003`) |
| `option_key`, `option_label` | Snapshot of the chosen cold, dead or cancellation reason (blank for Title Issues) |
| `category_key`, `category_label` | Snapshot (cancelled only) |
| `note` | Nullable FK → `LeadNote`; composite FK `(company_id, lead_id, note_id) → leads_leadnote(company_id, lead_id, id)` |
| `deal` | Nullable FK → `deals.Deal`; unique (one originating record per deal); composite FK `(company_id, deal_id) → deals_deal(company_id, id)` |
| `request_id` | Nullable UUID |
| `request_fingerprint` | Char 64, SHA-256 of the normalised submission |
| actor identity | `_Identity` (actor, operator, source) [CODE pattern] |
| `created_at` | Timestamp |

Constraints:
* `cold` / `dead` ⇒ `move_reason` set, kind equal to the gate, cancellation columns and `deal` null;
* `cancelled` ⇒ `cancellation_category` set, `move_reason` null, `deal` null. The cancelled deal is identified by `Deal.cancelled_at` and the `deal_cancelled` event (data: deal and record ids), because `deal` is unique to the originating hand-off record [OWNER Q2];
* `under_contract` ⇒ `deal` set, reason columns null;
* partial unique `(company, request_id)` WHERE `request_id IS NOT NULL`;
* append-only: ORM guard, plus the existing `leads_append_only()` trigger attached to the new table [CODE pattern].

**Additive changes to existing tables** (F1), in the same `leads.0005`:
* unique `(company, lead, id)` on `leads_leadnote` and `leads_leadstagehistory`. Adding a constraint is not an UPDATE or DELETE, so the append-only trigger is unaffected; the unique index builds over existing rows.

**`LeadNote` association audit** [CODE]:
* `LeadNote` has company, lead, author, body (≤ 10,000 through the API), pinned and soft `deleted_at`. `notes.add_note` locks the lead and writes `note_added`.
* It is usable as the move note with **no column change**: only the unique constraint above, so the composite FK can prove the note belongs to the record's lead.
* The record holds the note's id, **never its text** (the L1b-3 rule that events and records carry identifiers only).
* Later edits or soft deletion of the note follow the ordinary note rules [PROP]. The record keeps pointing at the row; LEO's behaviour here is [UNK] (R3).

**Snapshot validity** [PROP]:
* The record stores the option's key and label as they were at the move.
* Renaming, disabling, Net/Excluded changes or category moves of an option never touch the record: the FKs are PROTECT and options are never deleted [CODE].
* Display uses the snapshot label; reporting uses the FK and key, which never change.
* An option disabled after the move stays on the record and on the lead's history ([INF] that LEO keeps it on existing leads).

---

## 4. Historical Deal preservation and the re-contracting boundary
* Deals are never deleted (trigger plus PROTECT) and never overwritten.
  * A Cancelled move of a lead with an open deal sets `status = cancelled` and `cancelled_at` [INF][PROP] (R6). Every other column is kept.
  * Closing is a later Operations milestone (`closed`).
* `Lead.deals` lists every attempt, newest first. `LeadDetail.current_deal` is the open one, or null.
* The hand-off creates a deal only when the lead has **no deal at all** (D2.2c-2). A lead with a cancelled or closed deal is refused with `409 recontract_not_supported` until LEO's re-contracting behaviour is confirmed [OWNER]. The schema already allows it.

---

## 5. Retail Listing field semantics (Q6)

| DealType key | Applicable | Must be null |
|---|---|---|
| `retail_listing` | `listed_at`, `listing_agreement_sent_on`, `projected_fee`, `scheduled_closing_date` | `contract_price`, `contract_sent_on` |
| any other key | `contract_price`, `contract_sent_on`, `projected_fee`, `scheduled_closing_date` | `listed_at`, `listing_agreement_sent_on` |

* The database enforces the "must be null" column (check on `deal_type_key`).
* The service enforces requiredness: [DOC]/[UNK], R4.
* UI labels follow the key [LEO]: "Listed at", "Listing agreement sent on".
* Retail Listing is seeded with key `retail_listing` and label "Retail Listing" [OWNER]. `is_builtin` is [UNK] (R5): propose `true` [PROP], which can be flipped later because the key is what matters.
* `Lead.list_price` (the Sales "Deal numbers" card [CODE]) is unrelated to `listed_at` and is not copied [PROP]. Whether LEO pre-fills one from the other: [UNK].

---

## 6. API request and response contracts [PROP]

### 6.1 `POST /api/v1/companies/{company_id}/leads/{lead_id}/move/` (permission `leads.edit`)
```json
{"expected_version": 7, "board": "<uuid>", "stage": "<uuid>", "reason": "",
 "request_id": "<uuid, optional>", "form": {"gate": "<key>", "...": "..."}}
```

| Gate | `form` fields |
|---|---|
| cold | `reason` (MoveReason id, kind cold) |
| dead | `reason` (kind dead); `note` optional |
| cancelled | `category`; `reason` (null or absent when the category has no enabled reasons); `note` |
| under_contract | `deal_type`; `contract_price` or `listed_at`; `projected_fee`; `scheduled_closing_date` optional; `contract_sent_on` or `listing_agreement_sent_on`; `dispo` (membership id); `tc` (membership id); `note` optional |

Protocol:
* A `form` for a destination without a gate: `409 gate_mismatch`, with `gate: null`.
* `form.gate` different from the computed gate: `409 gate_mismatch`, with the computed gate.
* A supported gate without `form`: `409 move_form_required`, with `gate {key, supported, requires}`.
* An unsupported gate: unchanged (`move_form_unavailable`, `pre_operation_hold_off`) [CODE].
* Top-level `reason` must be empty with a `form` (`400 reason_not_allowed`).
* Unknown form keys: `400 unknown_field` (campaign and bot keys included, deferred).
* `200`: `LeadDetail` (new `version`, `board`, `stage`; `current_deal` once deals exist).
* A replay (section 7) also answers 200 with `LeadDetail`, plus the response header `Idempotent-Replay: true`.

### 6.2 Reads
* `GET move-forms/` gains the `under_contract` form when Phase 5 ships. Deal-type options carry `key`, so the client can switch the Retail Listing fields.
* `LeadDetail.current_deal`: `{id, deal_type {id, key, label}, status, contract_price, listed_at, projected_fee, scheduled_closing_date, contract_sent_on, listing_agreement_sent_on, opened_at}` or null.

### 6.3 Errors

Shape as today [CODE]: `{"detail", "code", ...}`. Codes: `move_form_invalid` (400, with `fields: {"<field>": [{"code": "..."}]}`), `reason_not_allowed`, `gate_mismatch`, `move_form_required`, `deal_already_open`, `recontract_not_supported`, `seat_already_held` (Q3), `request_id_conflict`, plus the existing codes.

Field codes:
* `required`, `not_allowed`, `blank`, `too_long`;
* `option_not_found`, `option_disabled`, `option_wrong_category`;
* `invalid_amount`, `invalid_date`;
* `seat_holder_not_found`, `seat_holder_read_only`.

`detail` is generic English. **LEO's validation wording and error placement are [UNK]; none is invented.**

---

## 7. Idempotency and retry behaviour [OWNER][PROP] (revised in section 18)

* `request_id`: an optional client UUID, generated once per user submission and reused on every automatic retry of that submission. A new submission uses a new id.
* **Uniqueness scope: `(company, request_id)`**, a partial unique index WHERE `request_id IS NOT NULL` on `LeadGateRecord`.
  * The lookup uses the same scope, **never the lead**, so reuse against another lead is found.
  * The actor is not part of the key. It is stored on the record (`_Identity`) and compared on lookup.
* `request_fingerprint`: SHA-256 (hex, 64) of canonical JSON:
  * `{"v": 1, "lead": id, "board": id, "stage": id, "gate": key, "form": {...}}`;
  * form ids are lowercase UUIDs, amounts are normalised decimals (`"250000.00"`), dates are ISO, and the note is trimmed text. Only the hash is stored, never the note.
  * **`expected_version` is excluded**: it is a precondition, not the intent, so a retry after a version refresh still replays. The actor is excluded because it is compared separately.
* **Algorithm** (inside the transaction, at the position fixed by section 8):
  1. `pg_advisory_xact_lock` on a 64-bit hash of `(company_id, request_id)`. This serialises every submission carrying the same id, **whatever lead it names**. It is released at commit or rollback.
  2. Look up `LeadGateRecord` by `(company, request_id)`.
  3. **Found:**
     * same lead, same actor (source and membership) and same fingerprint → **replay**: no write; answer `200` with the lead's current `LeadDetail` and the header `Idempotent-Replay: true`;
     * a different lead, actor or fingerprint → `409 request_id_conflict`, with nothing written and no detail about the other lead.
  4. **Not found:** normal processing (lead lock, `expected_version`, validation, writes). The record is inserted with the id.
* **Concurrent duplicates:** the second submission waits on the advisory lock until the first commits or rolls back.
  * First committed → the second's lookup (a new statement under READ COMMITTED) sees the record and replays.
  * First rolled back → the second runs normally.
  * The partial unique index is the backstop if the advisory lock were ever bypassed. A 23505 on it rolls back the whole transaction, and the request is re-run once from the start; the re-run then resolves to a replay or a conflict.
* **What a replay returns:** the original success created exactly one history row, record, `stage_changed` event, note (if any) and deal (hand-off), and a replay creates none. The response body is the lead's **current** `LeadDetail` (not a stored copy). If someone changed the lead after the original commit, the response shows that.
  * Reconstructing the exact original body is rejected: it would mean storing a stale, large response.
  * The record id is in the lead's activity (`stage_changed` data), for a client that needs proof.
* **Refused requests** (400, 403, 404, 409) store nothing, so the same id can be retried after a correction only if the payload is unchanged. A different payload needs a new id, because no record exists to conflict with and the request is simply evaluated anew.
* **Without `request_id`:** a lost-response retry gets `409 version_conflict` with `current_version`, and the D2.2b reconciler applies [CODE frontend pattern]. No duplicate is possible.
* SQLite has no advisory locks. The SQLite suite tests the lookup and conflict rules sequentially; concurrency is PostgreSQL-only (section 14).

---

## 8. Transaction and row-lock ordering (revised: company-first)

**Established order in the code base** [CODE] (details in section 18.1): user → company → memberships → company-owned rows. The lead paths (edit, move, archive, notes, contacts) lock the lead row and nothing earlier. The seat paths are the one exception: lead → company `FOR SHARE` → holder membership `FOR SHARE` (`editing._seat_locked`, `seats.reauthorize`).

**Order for every gated submission** [PROP], one `transaction.atomic`, `@retry_on_deadlock`:

1. Permission check from the request's effective permissions (no lock) [CODE].
2. **Company row `FOR SHARE`.**
   * Refuse a suspended company from the locked row (`company_suspended`).
   * Re-read the acting membership (active, account active, not Read Only) and re-resolve `leads.edit`.
   * Every membership, access, override, status, removal and option writer locks this row `FOR NO KEY UPDATE` first [CODE], and the two modes conflict, so none of them can change these facts until commit.
3. **Advisory lock** on `(company_id, request_id)`, only when a `request_id` is sent (section 7), then the replay lookup.
4. **Lead row `FOR NO KEY UPDATE OF self`** through `scope.get_visible_lead` (`editing._lock_visible`) [CODE], then the `expected_version` comparison.
5. **Reads, without further row locks:**
   * target board, stage, gate and form match;
   * options (MoveReason, the cancellation category and reason, DealType) re-read and checked enabled and not removed;
   * hand-off holders (`seat_holder` without `lock=True`; their rows cannot change while step 2's lock is held);
   * the lead's deals and seats (written only under the lead lock).
6. Form validation (section 9). **Every refusal happens by the end of this step.**
7. **Writes, in order:**
   * `LeadNote`;
   * `Deal` insert (hand-off), or `UPDATE` of the open deal to `cancelled` (Cancelled);
   * `LeadSeat` (hand-off, empty seats only);
   * `LeadStageHistory`;
   * `LeadGateRecord`;
   * `Lead` (board, stage, `stage_entered_at`, version+1);
   * `LeadEvent`s.
   * Foreign-key checks take `FOR KEY SHARE` on referenced rows (company, memberships, options, lead). That mode is compatible with the shares already held and with the writers' `FOR NO KEY UPDATE`.

There are **no locks after the lead other than this transaction's own writes**, and nothing earlier than the company is taken after it. Plain moves and edits keep their existing lead-only lock [CODE].

**Atomic hand-off:** yes. Deal, LeadGateRecord, LeadStageHistory, LeadEvent, LeadNote and LeadSeat are written in that one transaction with plain ORM saves; nothing runs outside it (no `on_commit`).

**A failure leaves the lead completely unchanged:**
* Every refusal precedes the first write, and the `Lead` row is written last.
* Any later exception (a constraint violation such as 23505 or 23514, a trigger refusal, a deadlock or serialisation failure) rolls back the whole transaction: no note, deal, seat, history, record or event survives, and the lead's board, stage and version are unchanged.
* A deadlock retry starts again from step 1.
* Tests compare full row counts and the lead's fields before and after (section 14).

---

## 9. Requiredness and evidence qualifications (Q5)

These are server rules [OWNER]. Their LEO basis is mostly [INF]: no incomplete form was submitted live. They return machine-readable codes only.

| Rule | Code when broken | Evidence |
|---|---|---|
| Cold `reason` required | `required` | [INF] |
| Cold has no `note` field | `unknown_field` | [LEO] |
| Dead `reason` required | `required` | [INF] |
| Dead `note` optional (trimmed; ≤ 10,000; empty = none) | `too_long` | [LEO] field optional |
| Cancellation `category` required, enabled, the company's | `required` / `option_disabled` / `option_not_found` | [INF] |
| Cancellation `reason` required when the chosen category has ≥ 1 enabled reason; must be enabled and in that category | `required` / `option_disabled` / `option_wrong_category` | [INF][PROP] |
| Cancellation `reason` refused when the category has no enabled reason (Title Issues) | `not_allowed` | [LEO] no reason step; generalisation [INF][PROP] |
| Cancellation `note` required when the chosen reason has `requires_note` ("Other") | `required` | [INF] ([DOC]) |
| Cancellation `note` optional otherwise, including Title Issues | — | [LEO] field structure |

**Custom reasons (generalisation)** [INF][PROP]:
* A category's reason requirement follows its **enabled reasons at submission time**, not its key.
  * A company that adds a reason to Title Issues makes a reason required there.
  * A category whose reasons are all disabled requires none.
* A custom reason requires a note only if its `requires_note` is true (none of the seeded non-Other reasons do).
* LEO's behaviour for custom reasons is [UNK] (R1).

---

## 10. Permission boundaries

* Every gated move needs:
  * `leads.edit` [CODE];
  * the scoped lead (out of scope, deleted or another company's → `lead_not_found`) [CODE];
  * an active, non-suspended company [CODE];
  * a target board the actor can see (`visible_boards`, else `board_not_found`) [CODE].
* **Option ownership:** every option is looked up with the URL company and the expected kind or category. "Absent" and "another company's" both answer `option_not_found`. The composite FKs refuse cross-company rows at the database level.

### 10.1 Seats: initial assignment versus reassignment (Q3)

| Case | Who | D2.2c-2 behaviour |
|---|---|---|
| Hand-off, Dispo / TC seat **empty** | anyone with `leads.edit` (not Read Only) | **Allowed:** initial assignment through `seats.HANDOFF` [OWNER] |
| Hand-off, seat **held by the chosen member** | same | No change, no error [PROP] |
| Hand-off, seat **held by another member** | anyone, Admins included | **Refused: `409 seat_already_held`**, nothing written. Reassignment is deferred [OWNER]; LEO behaviour [UNK] (R4) |
| Seat endpoints `PUT` / `DELETE …/seats/{role}/` | Admins only | **Unchanged** [CODE] |

* `seats.HANDOFF`: `authorize` allows roles `operations` and `tc` only when `effective.allows("leads.edit")`.
* The hand-off re-reads the actor's membership and re-resolves `leads.edit` **after** taking the company row `FOR SHARE` (step 2 of section 8), so a concurrent demotion or permission removal wins. The HANDOFF context does not call the lead-first `_seat_locked` sequence.
* The context is reachable only from the hand-off service; the seat endpoints never pass it.
* An Admin who wants a different holder uses the existing Admin seat endpoint before or after the hand-off.

### 10.2 Sales-only hand-off (Q4): deferred
* A member who cannot view the Operations board kind gets `404 board_not_found` on a hand-off, exactly as today [CODE]. No exemption is implemented.
* **Possible future design (for approval only, not implemented):**
  * a dedicated permission (for example `leads.handoff`), granted per role;
  * it would allow exactly one target, the `under_contract` board's first stage, through the hand-off gate, without granting Operations board visibility;
  * the lead would stay visible to the member through their Sales seat (own scope) and the Sales hand-off column [CODE].
  * Needs: catalog registration, `sync_permissions`, a visibility exception confined to `move_lead`'s board check, and tests that nothing else becomes visible. R8 first.

---

## 11. Migration dependency and rollout plan

| Phase | Migration | Depends on | Contents |
|---|---|---|---|
| 1 | `deal_settings.0002_dealtype` | `deal_settings.0001_initial` | DealType table, constraints, index |
| 1 | `deals.0001_initial` | `leads.0001_initial`, `deal_settings.0002_dealtype`, `accounts.0003_companymembership_access_level_jobrole_and_more` | Deal table, constraints, partial unique, composite FKs (RunSQL), guard trigger; reverse refuses while deals exist |
| 2 | `deal_settings.0003_option_identity_keys` | `deal_settings.0002` | Unique `(company, id, kind)` on MoveReason; unique `(company, category, id)` on CancellationReason (additive) |
| 2 | `leads.0005_leadgaterecord` | `leads.0004_lead_board_live_idx`, `deals.0001_initial`, `deal_settings.0003` | F1 uniques on LeadNote and LeadStageHistory; LeadGateRecord with composite FKs; append-only trigger attachment; reverse refuses while records exist |

* The **leads chain stays intact**: nothing in `leads.0001`–`0004` changes. `leads.0005` is appended in Phase 2, because the record is lead history and shares the leads append-only trigger function.
* **Rollout:**
  1. Each phase is tested on SQLite and on `leo_crm_test` (with approval).
  2. Then a separately approved `leo_crm_dev` backup and migration.
  3. Then the deal-type backfill: `seed_default_deal_types --apply`, separately approved.
* No data is seeded by migrations, which matches D2.2c-1.

---

## 12. Frontend integration sequence (no frontend change in D2.2c-2)
1. After Phase 3 (Cold, Dead, Cancelled):
   * a drag or stage-picker POST without a form gets `409 move_form_required`, which opens the dialog built from `GET move-forms/` (already published);
   * resubmit with `form`, the same `expected_version` and a `request_id`;
   * a category change clears reason and note [LEO]; Move lead stays enabled while incomplete [LEO];
   * map field codes to inline messages (wording [UNK]).
2. After Phase 5 (hand-off): the hand-off dialog (deal types with keys, Retail Listing fields, member pickers excluding Read Only); show `seat_already_held` and `recontract_not_supported`; render `current_deal`.
3. Ambiguous results: retry with the same `request_id`; on `version_conflict` without a `request_id`, the D2.2b reconciler applies. Board counts and the hand-off column follow the D2.2b invalidation [CODE frontend pattern].
4. `move_form_unavailable` and `pre_operation_hold_off` keep the D2.2b rollback and toast.

---

## 13. Phases and dependency order

| Phase | Content | Depends on |
|---|---|---|
| R | Read-only LEO research R1–R9 | — |
| 0 | Docstring-only label fixes in `move_forms.py` / `defaults.py` ([LEO] → [INF] requiredness) | — |
| **1** | **Deal foundation:** DealType, Deal, constraints, partial unique, Retail Listing structure, seeding and backfill of deal types, tests (section 15) | — |
| 2 | LeadGateRecord (`leads.0005`, `deal_settings.0003`); move service form plumbing; `request_id` replay; error codes | 1 |
| 3 | Cold, Dead, Cancelled `supported=True` with section 9 validation | 2 |
| 4 | Deal-type read in `move-forms`; `LeadDetail.current_deal` | 1 |
| 5 | Hand-off: `seats.HANDOFF` (initial only); deal creation; `UNDER_CONTRACT.supported=True`; Cancelled cancels an open deal | 2–4, R4/R6 answers or owner sign-off |
| 6 | PostgreSQL concurrency suite and mutation checks; dev migration and backfill (separate approvals) | each phase |
| 7 | Frontend D2.2c-3 | 3, 5 |

Pre-operation hold: no phase; refused. A future switch would be a company setting read by `gates.check` [PROP]; R7.

---

## 14. Test plan (all phases)

**SQLite**
* Constraints: unique keys, status and timestamp consistency, applicability by key, non-negative amounts, partial unique (a second open deal refused; open after cancelled allowed), cross-company refused by `save()`.
* Gate validation (section 9), each code; gate protocol codes; replay and `request_id_conflict`.
* **Refusal leaves everything unchanged:** row counts of notes, deals, seats, history, records and events, plus the lead's version, board and stage, compared before and after.
* Seats: HANDOFF initial only; `seat_already_held`; the seat endpoint stays Admin-only (regression); Read Only holder refused.
* Re-contract refused. Query counts flat. OpenAPI valid with warnings as errors.

**PostgreSQL**
* Constraint structure (`pg_constraint` rows for every composite FK, including the key-carrying DealType FK; partial index predicate in `pg_indexes`; triggers in `pg_trigger`).
* Raw-SQL refusals: 23503 cross-company, 23505 second open deal, 23514 applicability, trigger refusals of DELETE and terminal-status change, and a key UPDATE on a referenced DealType.
* **Concurrency:**
  * two open-deal inserts for one lead without the service (one 23505);
  * two hand-offs with the same version (one deal);
  * the same `request_id` twice at once (one write, one replay);
  * a hand-off against Disable or Remove of its deal type;
  * a cancellation against Disable of its reason;
  * a hand-off against actor demotion or permission removal;
  * a hand-off against holder removal (`seat_holder_not_found`);
  * a hand-off against deal-type seeding (no deadlock).
* **Lock-order interactions (section 18.1):**
  * a gated move against a member removal of the actor or of a chosen holder, both orders;
  * a gated move against an access-level demotion or a `leads.edit` override removal;
  * a gated move against company suspension;
  * a cancellation against Disable of its reason, and a hand-off against Disable or Remove of its deal type (both orders, through a company-first option writer);
  * a gated move against `ensure_default_move_options` / `ensure_default_deal_types` (serialised, no deadlock);
  * a gated move against a concurrent `assign_seat` on the same lead (lead-first seat path against company-first gated path: both complete, no deadlock, one `version_conflict`);
  * a gated move against a plain move or edit of the same lead;
  * workspace provisioning in parallel with gated moves in another company (no waits);
  * the same `request_id` on two different leads at once (one write, one `request_id_conflict`);
  * a timeout probe: no test may wait past `lock_timeout`.
* Migration forward, reverse and reapply; reverse refused when rows exist; pinned plans and counts updated.
* Mutation checks for each guard.

---

## 15. Phase 1 implementation plan: Deal foundation (not implemented)

### 15.1 Scope
* DealType and Deal models with every constraint in section 3.1.
* Deal-type defaults with seeding, provisioning hook, admin hook and backfill command, following the D2.2c-1 pattern.
* Tests.
* **No** API, serializers, gate change, hand-off service or frontend.

### 15.2 Exact files

| File | Change |
|---|---|
| `apps/deal_settings/models.py` | + `DealType` |
| `apps/deal_settings/deal_types.py` (new) | Stable keys (`RETAIL_LISTING`, built-in keys) |
| `apps/deal_settings/defaults.py` | + `DEAL_TYPES`, `ensure_default_deal_types`, `seed_new_company_deal_types`, `plan_default_deal_types` (separate functions; the move-option functions are unchanged) |
| `apps/deal_settings/management/commands/seed_default_deal_types.py` (new) | Dry run unless `--apply`, `--company SLUG` |
| `apps/deal_settings/migrations/0002_dealtype.py` (new, hand-written) | Table, constraints, index |
| `apps/deals/__init__.py`, `apps.py`, `models.py`, `migrations/__init__.py`, `migrations/0001_initial.py`, `tests/__init__.py`, `tests/pg/__init__.py` (new) | Deal model; migration with `CreateModel`, RunSQL composite FKs, guard trigger, reverse guard |
| `config/settings/base.py` | + `"apps.deals"` in `LOCAL_APPS` |
| `apps/accounts/provisioning.py` | Call `seed_new_company_deal_types(company)` after the move options |
| `apps/accounts/admin.py` | Call `ensure_default_deal_types(obj)` in `save_model` |
| `apps/deal_settings/tests/test_deal_types.py` (new) | Defaults, idempotency, customised types survive, soft-removal rule, built-in removal refused, isolation, command |
| `apps/deals/tests/test_deal_model.py` (new) | Status and timestamp checks, applicability by key, partial unique (open versus historical), cross-company `save()` refusal, ORM delete guard, `deal_type_key` copied |
| `apps/deal_settings/tests/pg/test_pg_deal_types.py` (new) | Constraint structure; 23505 / 23514; key UPDATE refused while referenced |
| `apps/deals/tests/pg/test_pg_deals.py` (new) | Composite FK structure (lead, deal type with key, opened_by); partial index predicate; trigger (DELETE, terminal status); concurrent open inserts (one 23505); reverse refused with rows; forward, reverse and reapply |
| `apps/authn/tests/test_workspace_create.py` | Query pin 48 → 49 (one bulk insert of deal types) |
| `apps/access/tests/pg/test_pg_migrations.py` | Migration count 56 → 58; tables 54 → 56; `deal_settings_` table list + `deal_settings_dealtype`; `deals_` table list; order assertions |
| `apps/access/tests/pg/test_pg_rollback.py` | `accounts.0002` plan gains `deals.0001_initial` (before `leads.0001`) and `deal_settings.0002_dealtype` (before `deal_settings.0001`); `deals` and the new table in `gone` / app lists |
| `apps/leads/tests/pg/test_pg_leads_migrations.py` | `leads zero` plan starts with `deals.0001_initial`; the `deals_deal` table is excluded from the others-unchanged snapshot. The guard test still passes because no deals exist; a new case asserts leads zero is refused (by `deals.0001`'s guard) when a deal exists |
| `docs/stage-d2-2c-2-phase-1-deal-foundation-implementation-note.md` (new) | Implementation note |

* **Serializers: none.** No Phase 1 API consumes them. `current_deal` and the deal-type read arrive in Phase 4.
* **Django admin registration:** none [PROP], to avoid an unreviewed edit path. It can be added later as read-only.

### 15.3 Default deal types [DOC][OWNER]
In this order, all `is_builtin = true`:
* `novation` Novation, `cash` Cash, `creative` Creative, `wholetail` Wholetail, `fix_and_flip` Fix and Flip, `buy_and_hold` Buy and Hold, `jv` JV [DOC];
* `retail_listing` Retail Listing [OWNER]; built-in status [UNK] (R5).

Custom types observed in one workspace (Cash MLS; Pending / On Hold / Future) are not seeded [INF].

### 15.4 Migration design
* **`deal_settings.0002_dealtype`:** additive; `CreateModel(DealType)` with options constraints and index; no RunSQL needed (all keys are local). Reverse drops the table, and is safe because no deal can reference it once `deals.0001` is reversed first (dependency order).
* **`deals.0001_initial`:**
  * `CreateModel(Deal)` with check constraints and the partial unique.
  * RunSQL for the three composite FKs, each with a DROP reverse.
  * RunSQL creating `deals_deal_guard()` and its BEFORE UPDATE OR DELETE trigger, with DROP reverses.
  * A first-in-reverse `RunPython(nothing, refuse_while_rows_exist)` refusing while `Deal` rows exist (as `leads.0001` [CODE]).
  * Dependencies as in section 11.
  * PostgreSQL-only SQL is guarded by `connection.vendor` in RunPython, or written as RunSQL that the SQLite suite skips. The suite runs `--nomigrations`, so the models must declare every non-SQL constraint, and the autodetector comparison must report no changes.

Locks in Phase 1: deal-type seeding takes the company row `FOR NO KEY UPDATE` first, as move-option seeding does [CODE]. No other Phase 1 code locks rows.

### 15.5 Acceptance for Phase 1
* SQLite full suite green; new PostgreSQL tests green on `leo_crm_test` (with approval).
* In-process migration comparison: no changes. OpenAPI unchanged. `git diff --check` clean.
* Mutation checks:
  * drop the partial-unique condition;
  * flip applicability;
  * remove the trigger's DELETE branch;
  * drop the key from the composite FK;
  * let seeding re-add a removed custom type.

### 15.6 Phase 1 risks
* The pinned rollback and migration tests (F2) must change in the same commit.
* The `accounts.0003` rollback test reverses `deals.0001`. It is empty in that test, so the guard passes.
* The key-carrying composite FK relies on `DealType.key` never changing. That is enforced by ON UPDATE NO ACTION while referenced, and by convention otherwise.

---

## 16. Open LEO research questions (read-only)

| # | Question | Research |
|---|---|---|
| R1 | Do Cold, Dead and Cancelled refuse incomplete submissions? Wording and placement; behaviour with custom reasons [INF]/[UNK] | Submit incomplete forms in a test workspace without completing a move |
| R2 | Does a manual move into Sold / Not Selling preselect the column's reason? [UNK] | Open "Move to Dead" from each Dead column |
| R3 | Is the move note shown as a lead note? Can it be edited or deleted? [UNK] | Inspect a lead moved to Dead with a note |
| R4 | Hand-off field requiredness; behaviour when Dispo / TC are already held [UNK] | Open the Under Contract form on a lead with held seats; do not submit |
| R5 | Retail Listing: built-in or custom [UNK] | Settings → Deals → Deal Types |
| R6 | What Cancelled does to the deal and seats; whether a cancelled lead can be re-contracted [UNK] | Inspect a cancelled deal's history |
| R7 | Pre-operation hold switch location and prompt [UNK] | Settings, read only; do not toggle |
| R8 | Can a Sales-only role hand off? [UNK] | Owner knowledge, or observation with such a role |
| R9 | What a deal shows after its deal type is removed or disabled [UNK] | Inspect an existing deal of a disabled or removed type, if one exists |

---

## 17. Alternatives rejected

| Alternative | Why rejected |
|---|---|
| Per-workflow endpoints | They duplicate the target checks and let the client choose a gate that disagrees with the destination. |
| Contract fields on `Lead` | Overwritten by re-contracting; contradicts Q1 and the specification's deals schema. |
| Deal owning board and stage | Breaks D2.0 lead-based reads; contradicts Q1 (Lead keeps board and stage). |
| An `is_listing` flag or label matching for Retail Listing | Q1/Q6: a stable key decides; a flag would be a second source of truth. |
| Reusing `contract_price` for "Listed at" | Q6. |
| Columns on `LeadStageHistory` | An append-only, pinned table; most moves are ungated. |
| A separate move-note table | Q2: reuse LeadNote. |
| Hard deletion of referenced deal types | Loses historical deals' types. |
| Global `Idempotency-Key` middleware | The gate record already provides a per-submission key. |
| Opening the seat endpoints to `leads.edit` | Violates the approved Admin-only seat management (Q3). |

---

## 18. Final architecture review (revision 3)

### 18.1 Lock-order findings [CODE]

| Service | Order |
|---|---|
| Provisioning (`accounts/provisioning.py`) | user `FOR NO KEY UPDATE` → inserts (company created in the same transaction; move-option seeding inserts only) |
| Access level, status, job roles, overrides (`accounts/services.py`), member removal (`members/removal.py`), invitations, teams, availability | company `FOR NO KEY UPDATE` → memberships `FOR UPDATE` → their own rows |
| Option seeding (`deal_settings/defaults.py`), board seeding | company `FOR NO KEY UPDATE` → inserts |
| Lead creation (`leads/services.py`) | `LeadCounter` `FOR UPDATE` → inserts (the creation seat holder is read without a lock) |
| Edit, move, archive, delete, notes (`leads/editing.py`, `notes.py`) | lead `FOR NO KEY UPDATE OF self` only |
| Contacts (`leads/contacts.py`) | link or contact rows (L1b-4a.1 order) |
| Seats (`editing._seat_locked`, `seats.py`) | lead → **company `FOR SHARE`** → holder membership `FOR SHARE` |

* **No company-first service locks a lead, a seat or an option row** [CODE]: nothing outside `apps/leads` reads leads, and member removal does not inspect seats. The seat path's lead → company order is therefore deadlock-free today.
* It is **inconsistent with the company-first convention**, and becomes a deadlock risk as soon as a company-first service locks leads, for example the open item "member removal cleans up seats".
* **Recommendation** (not a D2.2c-2 change; needs its own approval): realign `_seat_locked` to company `FOR SHARE` → lead before any company-first lead writer is added.
* **Rows the gated workflow needs to lock:** the company (SHARE), the request id (advisory, optional) and the lead (NO KEY UPDATE). Memberships, options and deals need no row locks, because their writers all take the company row first (memberships, options) or the lead row first (deals, seats).
  * **Invariant to keep, with a test:** every writer of memberships, access, options and deal types locks the company row `FOR NO KEY UPDATE` first.
* **Interactions:**
  * **Move or hand-off against member removal or demotion:** serialised on the company row.
    * If removal or demotion commits first, the move re-reads and refuses (`not_authorized`, `seat_holder_not_found`).
    * If the move commits first, the removal runs after it. A removed member may then still hold a seat: the pre-existing L1b-2 open item, unchanged.
  * **Move against option Disable or Remove:** serialised on the company row; the move re-reads the option after its lock (`option_disabled`).
  * **Move against provisioning:** provisioning locks only its user and creates a company nobody else can see until commit, so there is no interaction.
  * **Move against suspension:** the suspension UPDATE takes the company row `FOR NO KEY UPDATE`, so the two are serialised; the move reads the status from its locked row.
  * **Move against the lead-first seat path on one lead:**
    * one side holds the company `FOR SHARE` and waits for the lead; the other holds the lead and asks for the company `FOR SHARE`;
    * two `FOR SHARE` locks are compatible, so the second is granted and that transaction finishes; there is no cycle;
    * PostgreSQL grants a compatible row lock without queueing behind a waiting conflicting locker; the section 14 test confirms it.
  * **Move against a plain move or edit:** both lock the lead; the second gets `version_conflict` (or a replay).
* **Residual, pre-existing:** account deactivation locks the `User` row, not the company, so a holder's account can be deactivated concurrently. The existing seat path shares this. Accepted and documented.

### 18.2 Final idempotency constraint and algorithm
* Partial unique `leads_gaterecord_company_request_unique` on `(company_id, request_id) WHERE request_id IS NOT NULL`.
* `pg_advisory_xact_lock` on `(company_id, request_id)` taken after the company lock and before the lead lock. It is the only advisory lock in the transaction, so it adds no cycle.
* The lookup is by `(company, request_id)`. A replay requires the same lead, actor and fingerprint; anything else is `409 request_id_conflict`.
* The fingerprint is versioned (`"v": 1`) SHA-256 over canonical JSON, excluding `expected_version`.
* A replay returns the current `LeadDetail` with `Idempotent-Replay: true` and writes nothing. Section 7 has the full detail.
* **Verified:** reuse against another lead is detected, because neither the lookup nor the uniqueness is scoped to the lead, and concurrent duplicates are serialised by the advisory lock with the unique index as backstop.

### 18.3 Migration and reverse assessment
* **Graph** (acyclic):
  * `deal_settings.0001` → `accounts.0003`;
  * `deal_settings.0002` → `deal_settings.0001`;
  * `deals.0001` → `leads.0001`, `deal_settings.0002`, `accounts.0003`;
  * `deal_settings.0003` → `deal_settings.0002`;
  * `leads.0005` → `leads.0004`, `deals.0001`, `deal_settings.0003`.
  * No ancestor of `leads.0001` or of `deal_settings.0002` depends on `deals`, so no cycle is possible.
* **Composite FKs:**
  * immediate (not deferrable), MATCH SIMPLE, NO ACTION, so a nullable column skips its check;
  * targets: unique `(company, id)` on Lead [CODE], membership [CODE], Deal; `(company, id, key)` on DealType; `(company, id, kind)` on MoveReason and `(company, category, id)` on CancellationReason (`deal_settings.0003`); `(company, lead, id)` on LeadNote and LeadStageHistory (`leads.0005`).
  * Each target constraint is created before the FK that uses it: same migration, earlier operation, or a dependency.
* **Django's own FKs** are `DEFERRABLE INITIALLY DEFERRED` [CODE convention]: PROTECT-backed refusals on a raw DELETE surface at COMMIT. PostgreSQL tests must commit, or use `SET CONSTRAINTS ALL IMMEDIATE`, to observe them.
* **Partial unique:** `deals_deal_one_open_per_lead` on `(lead_id) WHERE status = 'open'`; Django creates it from the model on both engines.
* **Triggers:** `deals_deal_guard` (refuses DELETE, and status or identity changes of a terminal deal) and `leads_append_only` attached to `leads_leadgaterecord`. `DROP TABLE` and `TRUNCATE` (test flush) do not fire row triggers.
* **Reverse refusal:** each of `deals.0001` and `leads.0005` puts `RunPython(nothing, refuse_while_rows_exist)` as its **last** forward operation, so it runs **first** in reverse and refuses before dropping anything (the `leads.0001` pattern [CODE]).
  * Django commits each migration separately, so a multi-migration reversal may stop part-way. That state is valid and reapplying restores it.
  * `deal_settings.0002` and `0003` reverse freely: they hold configuration, and their dependants reverse first.
* **Pinned rollback-test changes:**
  1. `test_pg_rollback.py` `accounts.0002` plan: add `deals.0001_initial` and `deal_settings.0002_dealtype` (positions computed offline from the graph in Phase 1). The seeded fixture creates no deals, so the guard passes.
  2. `test_pg_leads_migrations.py`: the `leads zero` plan begins with `deals.0001_initial`; the "other tables unchanged" snapshot excludes `deals_deal`; add a case where an existing deal makes the reversal stop at `deals.0001`.
  * `test_pg_contact_migrations.py` is unaffected (its reversals stay above `leads.0001`).
  * All of this is testable on `leo_crm_test` with the existing guarded harness.

### 18.4 Deal and LeadGateRecord check

| Property | Enforced by | SQLite faithful? |
|---|---|---|
| One open deal per lead | Partial unique index | Yes, sequentially; **concurrency PostgreSQL-only** |
| Historical deals intact | `deals_deal_guard` trigger + ORM delete guard + PROTECT | ORM guard only; **trigger PostgreSQL-only** |
| DealType not deletable while referenced | PROTECT (ORM) + deferred FK (database) | ORM yes; **database refusal PostgreSQL** |
| Stable key unchangeable while referenced | Composite FK `(company, id, key)`, ON UPDATE NO ACTION | **PostgreSQL-only** (RunSQL) |
| Retail vs contract fields exclusive | Check on `deal_type_key` | Yes |
| Status and timestamps consistent | Check | Yes |
| `deal_type_key` equals the type's key | Composite FK + `save()` | `save()` only; **FK PostgreSQL-only** |
| No partial hand-off | One transaction, Lead written last | Yes (rollback); **real-constraint failure mid-transaction tested on PostgreSQL** |
| Record ↔ history one-to-one, same lead | OneToOne unique + composite FK `(company, lead, history)` | Unique yes; **composite PostgreSQL-only** |
| Snapshot integrity | Snapshot columns, PROTECT FKs, options never deleted | Yes |
| Note belongs to the lead | Composite FK `(company, lead, note)` | **PostgreSQL-only** |
| Deal ↔ originating hand-off record | Unique `deal` + check `under_contract ⇒ deal` | Yes |
| Reason kind matches the gate | Composite FK with kind + check | Check yes; **FK PostgreSQL-only** |
| Append-only record | ORM guard + `leads_append_only` trigger | ORM only; **trigger PostgreSQL-only** |
| Idempotent concurrency | Advisory lock + partial unique | **PostgreSQL-only** |

### 18.5 Remaining blockers
**None for Phase 1.** Open items:
* **Before Phase 5:** R4 and R6 answers, or the owner's sign-off on the proposed refusals (`seat_already_held`, `recontract_not_supported`).
* **Before adding any company-first service that locks leads:** realign the seat path (section 18.1). This is not required for D2.2c-2.
* **The invariant "every membership, option and deal-type writer locks the company first"** must hold for the future settings APIs; add a test with each such API.
