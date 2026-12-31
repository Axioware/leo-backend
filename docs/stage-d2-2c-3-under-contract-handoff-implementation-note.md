# D2.2c-3: Under Contract hand-off, H1, H2, H3 and H5 (implementation note)

Status: implemented. SQLite verified. Targeted PostgreSQL validation was run on `leo_crm_test` for H1, H3 and H5. All the migrations this work needs (`deal_settings.0004_handoffdefaults` included) are applied to `leo_crm_dev`.

Related notes:
* Design: `docs/stage-d2-2c-2-gated-move-workflows-design.md`.
* Foundations this work builds on:
  * `docs/stage-d2-2c-1-move-forms-implementation-note.md` (move-form options and the move-forms API);
  * `docs/stage-d2-2c-2-phase-1-deal-foundation-implementation-note.md` (`DealType`, `Deal`);
  * `docs/stage-d2-2c-2-phase-2-gate-records-implementation-note.md` (`LeadGateRecord`, gated submissions, idempotency).

Evidence labels:
* [LEO]: confirmed in live LEO.
* [DOC]: from the specification documents.
* [OWNER]: an owner decision.
* [CODE]: the current backend.
* [PROP]: a clone decision.
* [UNK]: not yet known.

## 1. Scope

| Milestone | What it adds |
|---|---|
| H1 | Two more built-in deal types. The deal-type part of the Under Contract move form. `current_deal` on Lead Detail. |
| H2 | The `HANDOFF` seat context: who may fill the Dispo and TC seats during a hand-off. |
| H3 | The transactional Under Contract hand-off: a Sales lead moves to Operations and its Deal is opened. |
| H5 | Company hand-off defaults: a settings API, preselection in the move form, and clearing on member removal. |

Out of scope:
* re-contracting;
* Sales-only hand-off (the design's Q4);
* Operations-side gates (Pre Operation hold, comping, offer ready, offers made);
* deal editing;
* deals, phone lines and report credit in member removal;
* the frontend (that is D2.2c-4, in the frontend repository).

## 2. H1: deal types, the move-form deal type and `current_deal`

**Deal types** (`apps/deal_settings/defaults.py`, `DEAL_TYPES`). Cash MLS (`cash_mls`) and Pending / On Hold / Future (`pending_on_hold_future`) are built in [LEO][OWNER].
* They come after Retail Listing, so every existing position is unchanged. The full list has ten types.
* New companies get them at provisioning (`seed_new_company_deal_types`) and from the Django admin's company creation.
* A company seeded before H1 gets them only from `ensure_default_deal_types`, which the admin or `seed_default_deal_types --apply` runs. Nothing runs it automatically.
* Seeding only adds missing keys. It never renames, reorders, re-enables or deletes a type.

**Foundation dependencies.** `DealType` and `Deal` come from Phase 1 (`apps/deal_settings`, `apps/deals`), and the gate record from Phase 2 (`leads.0005`). H1 adds no migration.

**Move form** (`GET /api/v1/companies/{company_id}/move-forms/`, `apps/leads/move_forms.py`). The `under_contract` gate publishes a `deal_type` field:
* It is required.
* Its options are the company's enabled, not-removed deal types in position order.
* Each option carries `position` and two variant flags, `contract_fields` and `listing_fields`. The flags come from the type's stable key: `deal_types.LISTING_KEYS` = {`retail_listing`}.

Variant fields carry `applies_when` `{field: "deal_type", option_flag}`. A field sent for the wrong variant is refused with `not_allowed`.

**Lead Detail** (`GET .../leads/{lead_id}/`).
* `current_deal` is the lead's open Deal, or null. These fields are read only:
  * `id`, `deal_type` `{id, key, label}`, `status`;
  * `contract_price`, `listed_at`, `projected_fee`;
  * `scheduled_closing_date`, `contract_sent_on`, `listing_agreement_sent_on`;
  * `opened_at`.
* Cancelled and closed Deals are history and never shown as current.
* Superseded by D2.3b-1 (`docs/stage-d2-3b-1-deal-editing-implementation-note.md`): the latest Deal stays
  current when it is cancelled or closed, and more fields were added.
* The read path prefetches the open Deal (`open_deals`), so the read does not add a query per lead.

## 3. Hand-off eligibility: Sales to Operations (`apps/leads/gates.py`)

The Under Contract gate is supported since H3, and only a lead coming from a **Sales** board meets it (`HANDOFF_ORIGIN_KINDS = {sales}`, `gate_into` / `gate_for`) [OWNER].
* A cross-board move from another kind into the Under Contract board falls back to the destination stage's own gate, if it has one.
* The Kanban hand-off column and the board's gate hints describe a Sales origin.
* The automation-only refusal (D1a-2a) and the Pre Operation hold check both run before the gate.

## 4. H2: Dispo and TC seat eligibility (`apps/leads/seats.py`)

* **Context.** `HANDOFF` fills only the Dispo seat (`operations`) and the TC seat (`tc`), and only as part of the hand-off.
  * The actor needs `leads.edit`. Admin access is not required.
  * Ordinary seat assignment and clearing (`assign_seat` / `clear_seat`) keep using `ASSIGN` / `CLEAR`, which stay Admin-only.
  * Any other seat is refused with `invalid_seat_role`.
* **Holder** (`handoff_holder`, `handoff_holders`). The holder must be:
  * an active membership of the same company, with an active account;
  * not Read Only;
  * holding the seat's **active** job role (`HANDOFF_JOB_ROLES`: Operations for Dispo, TC for TC).
* **Refusal codes** (on the `dispo` / `tc` field):
  * `seat_holder_not_found` (another company's member gets the same answer);
  * `seat_holder_read_only`;
  * `seat_holder_ineligible` (no active job role for the seat).
* **One member can hold both seats** when they hold both active job roles. Each seat is checked on its own.
* **Locks.** Holder membership rows are locked `FOR SHARE`, in a fixed role order. Job-role writers lock the company row first, and the hand-off holds that row `FOR SHARE`, so eligibility cannot change before commit.

**Retail Listing's Dispo exception** [OWNER] (`move_gates._handoff`):
* `tc` is always required.
* `dispo` is required for contract types and optional for a listing type (Retail Listing).
* If a Dispo is sent for Retail Listing, it is validated like any other holder.

## 5. H3: the transactional hand-off (`apps/leads/editing.py`, `apps/leads/move_gates.py`)

### 5.1 The form

`POST .../leads/{lead_id}/move/` with `form.gate = "under_contract"`. The form fields:

| Field | Rule |
|---|---|
| `deal_type` | Required. An enabled, not-removed type of this company. Otherwise `option_not_found` or `option_disabled`. |
| `contract_price` | Required for a contract type; `not_allowed` for a listing type. |
| `listed_at` | Required for a listing type; `not_allowed` for a contract type. |
| `projected_fee` | Required for every type. |
| `scheduled_closing_date` | Optional. |
| `contract_sent_on` | Optional for a contract type; `not_allowed` for a listing type. |
| `listing_agreement_sent_on` | Optional for a listing type; `not_allowed` for a contract type. |
| `dispo`, `tc` | Holders (section 4). |
| `note` | Optional. |

Value rules:
* Amounts are a JSON number or decimal string, at least 0, with at most 12 integer digits and 2 decimal places. Dates are `YYYY-MM-DD`. Anything else is `invalid`.
* A variant field sent as null or `""` counts as not sent.
* All field errors come back together: 400 `move_form_invalid` with `fields`.
* Idempotency and the `request_id` replay work as in Phase 2.

### 5.2 Transaction

The hand-off runs in one transaction, with the Phase 2 company-first lock order:
1. `leads.edit` is checked.
2. Company row `FOR SHARE`. A suspended company is refused, and the actor is re-read.
3. Request-id advisory lock and replay lookup.
4. Lead row lock and `expected_version`.
5. Target and gate checks, then `seats.authorize(HANDOFF)` for each hand-off seat.
6. Form validation. Holder rows are locked after the lead.
7. State checks under the lead lock, all 409:
   * the lead has an open Deal: `deal_already_open`;
   * the lead had any cancelled or closed Deal: `recontract_not_supported`;
   * a chosen Dispo or TC differs from the member already in that seat: `seat_already_held`, with `fields`.
     * A seat already held by the chosen member is kept unchanged.
     * An omitted optional Dispo leaves the seat as it is.
8. Writes, in this order:
   1. the `Deal` (status `open`, `opened_by` = the actor, the submitted figures and dates);
   2. a `LeadSeat` for each chosen seat that was empty;
   3. the `LeadNote`, if a note was sent;
   4. `LeadStageHistory`;
   5. the `LeadGateRecord`, linked to the history and the Deal;
   6. the Lead (board and stage, one version increment);
   7. the `stage_changed` event (carrying `gate_record` and `deal`);
   8. one `seat_assigned` event per filled seat, in role order;
   9. `note_added`, if there is a note.

Any refusal or later error rolls back everything: no Deal, seat, note, history, record or event is left, and the lead's board, stage and version are unchanged. PostgreSQL tests cover rollback and concurrent submissions (`apps/leads/tests/pg/test_pg_handoff.py`).

**Cancelled interaction.** A later move into Canceled & Stuck → Cancelled cancels the open Deal in the same transaction:
* the Deal gets status `cancelled`, `cancelled_at` and a version increment, and is never deleted;
* `stage_changed` carries `cancelled_deal`;
* the Dispo and TC seats are kept.

**Query budget** (`apps/leads/tests/test_handoff.py`). A hand-off that fills both seats and adds a note measured 48 queries on SQLite and 51 on PostgreSQL. The test caps are 48 and 51 (`HANDOFF_CAP`).

## 6. H5: hand-off defaults

**Model** (`deal_settings.HandoffDefaults`, migration `deal_settings.0004_handoffdefaults`).
* At most one row per company (unique `company`). No row means no defaults; nothing is seeded or backfilled.
* `dispo` and `tc` are nullable foreign keys to `CompanyMembership`, with `PROTECT`.
* Tenancy is enforced twice: `save()` refuses another company's member, and composite foreign keys `(company_id, dispo_id)` / `(company_id, tc_id)` → `accounts_companymembership(company_id, id)` enforce it in PostgreSQL.
* Job roles are never copied into the row. Eligibility is always read live.

**API** (`apps/deal_settings/views.py`, `handoff.py`):
* `GET /api/v1/companies/{company_id}/settings/deals/handoff-defaults/` returns:
  ```
  {"dispo": {id, label, eligible} | null, "tc": {id, label, eligible} | null}
  ```
* `PATCH` on the same URL takes a JSON object with `dispo` and/or `tc` (a membership id, or null to clear). It returns the same body as GET.

Permission and tenancy:
* Both methods need `settings.deals`. That is an Admin permission by default; a User can be granted it individually.
* The usual tenant rules apply first: a non-member gets 404, a suspended company gets 403.
* Responses are `Cache-Control: no-store`.

Errors:
* 400 `invalid_request` (the body is not an object);
* 400 `unknown_field`;
* 400 `handoff_defaults_invalid`, with `fields` `{dispo|tc: [{code}]}`. The codes are `invalid` (malformed id), `seat_holder_not_found`, `seat_holder_read_only` and `seat_holder_ineligible`;
* 403 `not_authorized`, `company_suspended`.

**Write order** (one transaction):
1. Company row `FOR NO KEY UPDATE`; a suspended company is refused.
2. The actor is re-read, and `settings.deals` is re-resolved from the database.
3. Each submitted member is checked with `handoff_holder(lock=True)`, the same eligibility as section 4.
4. The defaults row is locked or created, then written. An unchanged value writes nothing, and clearing a default that does not exist creates no row.

**Ineligible defaults.** A stored default whose member later loses eligibility is ignored, not deleted. This happens when the job role is removed or deactivated, the account is disabled, the member is demoted to Read Only, or the member is removed through the Django admin.
* The settings read shows `eligible: false`, so an Admin can replace it.

**Preselection** (move form):
* `dispo` and `tc` carry `default`. It is the stored member when that member is one of the field's offered (eligible) options, otherwise null.
* A default is only a preselection:
  * the hand-off still requires the holders to be submitted and validates them with the H2/H3 rules;
  * a default never fills a seat by itself;
  * Dispo stays optional for Retail Listing.
* The move-forms read takes 8 queries.

## 7. H5: member removal (`apps/members/removal.py`)

* **Preview** (`GET .../members/{membership_id}/removal/`):
  * `handoff_defaults` lists the defaults the member holds: `[]`, `["dispo"]`, `["tc"]` or `["dispo", "tc"]` (`handoff_defaults.roles_held_by`).
  * The removal version scheme is now `removal-v2`, and the version hash includes these defaults. A default set or cleared after the preview makes the confirm fail with `stale_removal_plan`.
* **Confirm.**
  * Under the same company row lock as the rest of removal, the defaults naming the member are cleared (`handoff_defaults.clear_member`, which only clears values that still name that member).
  * The result reports `handoff_defaults_cleared`.
  * This is atomic with the removal: if a later step fails, the defaults are restored with everything else.
* Setting a default also takes the company row first, so a removal waiting on that lock sees the new default (as a changed version).

## 8. Known limitations

* **Re-contracting is not supported** [OWNER]. A lead with any cancelled or closed Deal is refused (`recontract_not_supported`), and so is a lead with an open Deal (`deal_already_open`).
* **Hand-off origin.** Only a Sales board can hand off; a Sales-only hand-off (Q4) is deferred. The Operations gates (Pre Operation hold, comping, offer ready, offers made) stay unsupported.
* **Deals are create-only.** There is no deal edit or close API; Deals are opened by the hand-off and cancelled by the Cancelled gate only.
* **Hand-off seats are add-only.** It never replaces or clears a held Dispo or TC seat; changing a holder remains the Admin-only seat endpoints.
* **Removal does not cover deals yet.** Deals, phone lines and report credit are still `NOT_YET_SUPPORTED` there, so a removed member's Dispo or TC seats are not handed over by the removal flow.
* **Wording is unknown** [UNK]. LEO's validation wording and placement are not reproduced; `detail` stays generic English.
* **Older companies need a seed run for H1.** Companies created before H1 get the two new deal types only after `seed_default_deal_types --apply` (run on `leo_crm_dev` for both development companies).
