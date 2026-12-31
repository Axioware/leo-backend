# D2.2c-2 Phase 1: Deal foundation (implementation note)

Status: implemented and uncommitted. SQLite verified. PostgreSQL tests are written but have **not** been run. The migrations are written but **not** applied to any database.

Design: `docs/stage-d2-2c-2-gated-move-workflows-design.md` (sections 3.1, 4, 5, 15 and 18).

Evidence labels:
* [LEO]: confirmed in live LEO.
* [DOC]: from the specification documents.
* [OWNER]: an owner decision.
* [PROP]: a clone decision.
* [UNK]: not yet known.
* [CODE]: existing backend code.

## 1. Scope

What Phase 1 adds:
* **DealType** in `apps/deal_settings`, with stable keys, defaults, seeding, provisioning and admin hooks, and a backfill command.
* **Deal** in the new `apps/deals` app.
* Two migrations, plus tests.

What Phase 1 does **not** add (as approved):
* any API or serializer, and no `current_deal` on lead responses;
* LeadGateRecord or gated submissions, and no changes to Cold, Dead or Cancelled;
* hand-off submission, restricted seats, Dispo/TC reassignment or the Sales-only exemption;
* pre-op hold configuration, re-contracting transitions, frontend changes or Django admin registration.

## 2. DealType (`deal_settings.0002_dealtype`)

**Fields:**
* `company` (PROTECT);
* `key` (slug, max 64): stable, and behaviour is keyed on it, never on the label [OWNER];
* `label` (max 100);
* `position`, `is_builtin`, `is_enabled`, `removed_at`;
* timestamps.

**Constraints:**
* unique `(company, key)`, `(company, id)` and `(company, id, key)`; the last is the target of Deal's key-carrying FK;
* key not empty; label trimmed and not empty;
* `deal_settings_dealtype_builtin_not_removed`: a built-in type can be disabled, never removed [DOC];
* index `(company, position)`.

**Deletion is refused in three layers:**
1. the queryset `delete()` raises `DealTypeDeletionRefused`;
2. the model `delete()` raises it too;
3. on PostgreSQL, the trigger `deal_settings_dealtype_guard_trg` (BEFORE UPDATE OR DELETE) raises `integrity_constraint_violation`.

A custom type is soft-removed (`removed_at`), never deleted [PROP]. `DROP TABLE` and `TRUNCATE` (the test flush) do not fire the trigger.

**Identity is immutable** (review corrections M1 and M2). `company_id`, `key` and `is_builtin` never change after creation, whether or not a deal references the type:
* the model's `save()` compares them with the stored row (one read, on updates only) and raises `DealTypeIdentityChangeRefused`;
* `QuerySet.update()` and `bulk_update()` raise it when asked to write `company`, `company_id`, `key` or `is_builtin`;
* on PostgreSQL, the trigger `deal_settings_dealtype_guard_trg` is BEFORE UPDATE OR DELETE and refuses an UPDATE that changes any of the three (ERRCODE 23000). A no-op write of those columns is allowed.

So a built-in type can never become custom (and then be removed), a custom type can never pose as built-in, and a renamed key can never make seeding add the built-in again.

Label, position, `is_enabled` and `removed_at` stay editable. `removed_at` remains limited to custom types by the check constraint.

The deals' composite FK (ON UPDATE NO ACTION, immediate) still refuses renaming a referenced key. It is now defence in depth behind the trigger; a PostgreSQL test proves it with the trigger disabled inside its own rolled-back transaction.

**Stable keys** are in `apps/deal_settings/deal_types.py`. `RETAIL_LISTING = "retail_listing"`, and `LISTING_KEYS = {retail_listing}`.

## 3. Deal (`deals.0001_initial`)

**Fields:**
* `company`, `lead` (`related_name="deals"`), `deal_type`, all PROTECT;
* `deal_type_key`: a copy of the type's key, set in `save()`;
* `status`: open, cancelled or closed;
* `contract_price`, `listed_at`, `projected_fee` (NUMERIC 14,2);
* `scheduled_closing_date`, `contract_sent_on`, `listing_agreement_sent_on`;
* `opened_at`, `opened_by` (membership, nullable), `cancelled_at`, `closed_at`, `version`.

**Checks (both engines):**
* `deals_deal_status_timestamps`:
  * open: neither closing timestamp is set;
  * cancelled: only `cancelled_at` is set;
  * closed: only `closed_at` is set;
  * this check also refuses any other status value.
* `deals_deal_cancelled_after_opened` and `deals_deal_closed_after_opened`.
* `deals_deal_fields_by_type` (Q6, decided by the key):
  * `retail_listing`: `contract_price` and `contract_sent_on` must be empty;
  * any other key: `listed_at` and `listing_agreement_sent_on` must be empty;
  * `projected_fee` and `scheduled_closing_date` apply to every type.
* Non-negative amounts; `version >= 1`; `deal_type_key` not empty.

**Partial unique index** `deals_deal_one_open_per_lead` on `(lead_id) WHERE status = 'open'`:
* a lead has at most one open deal;
* any number of cancelled or closed deals are allowed, and none of them blocks a new open one.

**Indexes:** `(company, lead, opened_at)` and `(company, status)`.

**ORM behaviour:**
* `save()` runs `check_same_company(self, "lead", "deal_type", "opened_by")`; a mismatch raises ValidationError `cross_company`.
* `save()` copies `deal_type_key` from the type. A partial save whose `update_fields` names `deal_type` (or `deal_type_id`) also writes `deal_type_key` (review correction L1).
* `delete()` and the queryset `delete()` raise `DealDeletionRefused`.

**PostgreSQL only (RunSQL):**
* Composite FKs, all immediate, MATCH SIMPLE and NO ACTION:
  * `deals_deal_company_lead_fk`: `(company_id, lead_id)` → `leads_lead(company_id, id)`;
  * `deals_deal_company_type_key_fk`: `(company_id, deal_type_id, deal_type_key)` → `deal_settings_dealtype(company_id, id, key)`;
  * `deals_deal_company_opened_by_fk`: `(company_id, opened_by_id)` → `accounts_companymembership(company_id, id)`. A NULL `opened_by_id` skips this check.
* Trigger `deals_deal_guard_trg` (BEFORE UPDATE OR DELETE):
  * DELETE is refused;
  * `company_id`, `lead_id` and `opened_at` never change;
  * once a deal is cancelled or closed, `status`, `deal_type_id`, `deal_type_key`, `cancelled_at` and `closed_at` no longer change. Its figures stay editable.
  * ERRCODE is `integrity_constraint_violation` (23000).

**Re-contracting:** no service creates a second deal for a lead [OWNER]. The schema allows a new open deal after a cancelled one; R6 is still [UNK].

**Deferred owner decision (review finding L5):** a finished (cancelled or closed) deal still allows changes to its figures (`contract_price`, `listed_at`, `projected_fee`), its dates, `opened_by` and `version`. Only its status, type and closing times are frozen, as design section 3.1 specifies. Whether finished deals should freeze more must be decided by the owner **before deal editing is implemented**. Phase 1 deliberately leaves the trigger's freeze policy unchanged.

## 4. Migration graph

* `deal_settings.0002_dealtype` → `deal_settings.0001_initial` and `accounts.0003`.
* `deals.0001_initial` → `leads.0001_initial`, `deal_settings.0002_dealtype` and `accounts.0003`.
* `leads.0001`–`0004` are unchanged.

Offline plans, computed on in-memory SQLite:
* `deals zero` reverses `deals.0001`.
* `deal_settings zero` reverses `deals.0001`, then `deal_settings.0002`, then `0001`.
* `leads zero` reverses `leads.0004`, `0003`, `0002`, then `deals.0001`, then `leads.0001`.
* `accounts 0002` now includes `deals.0001` (just before `leads.0001`) and `deal_settings.0002` (just before `deal_settings.0001`).

**Reverse behaviour:**
* `deals.0001`'s last forward operation is `RunPython(nothing, refuse_while_rows_exist)`, so in reverse it runs first. It raises `IrreversibleError` while any deal exists, and nothing is dropped.
* `deal_settings.0002` reverses freely: it drops the trigger, its function and the table.

## 5. Seeding and provisioning

Defaults, in this order, all built-in [DOC][OWNER]:
1. Novation
2. Cash
3. Creative
4. Wholetail
5. Fix and Flip
6. Buy and Hold
7. JV
8. Retail Listing

**`ensure_default_deal_types(company)`:**
* uses `@retry_on_deadlock` and `atomic(savepoint=False)`;
* locks the company row FOR NO KEY UPDATE first;
* adds only the keys that are missing. It never renames, reorders, re-enables, restores or deletes.
* Used by `CompanyAdmin.save_model` (on create, after the move options) and by the backfill command.

**`seed_new_company_deal_types(company)`:**
* used by `provision_workspace` only, after the move options;
* one bulk INSERT; refuses to run outside a transaction;
* the company row is already locked FOR NO KEY UPDATE by `ensure_default_job_roles`, earlier in the same transaction.

**`plan_default_deal_types(company)`:** reads only.

**`manage.py seed_default_deal_types [--company SLUG] [--apply]`:** a dry run unless `--apply`. It covers every company, suspended ones included. **It has not been run against any database.**

Workspace-creation query pin: 48 → 49. Measured: the only added query is `INSERT INTO "deal_settings_dealtype"`.

## 6. Pinned tests updated

| File | Change |
|---|---|
| `apps/authn/tests/test_workspace_create.py` | 48 → 49 (measured) |
| `apps/access/tests/pg/test_pg_migrations.py` | 56 → 58 migrations; 54 → 56 tables; `deal_settings_dealtype`; `deals_` list; dependency order; no data from migrating includes `deal_settings` and `deals` |
| `apps/access/tests/pg/test_pg_rollback.py` | `accounts.0002` plan (computed offline); new tables in `gone`; `deals` in the migration filter; `applied("deals") == []`; the `access zero` function and trigger lists gain the two guards |
| `apps/access/tests/pg/test_pg_schema.py` | `RAW_FOREIGN_KEYS` gains the three deal FKs **and** `deal_settings_creason_company_category_fk` (a D2.2c-1 omission in this exact pin); trigger and function lists gain the two guards; checks and uniques subsets extended |
| `apps/teams/tests/pg/test_pg_teams_integrity.py` | The `teams zero` function list gains the two guards |
| `apps/leads/tests/pg/test_pg_leads_migrations.py` | `leads zero` plan includes `deals.0001`; snapshots leave out `deals_deal`; new case: reversal stops at `deals.0001` while a deal exists |

## 7. Tests

**SQLite:**
* `apps/deal_settings/tests/test_deal_types.py`: 31 tests (identity immutability through `save()`, `update()` and `bulk_update()`; editable non-identity fields; no reseeding after a refused rename);
* `apps/deals/tests/test_deal_model.py`: 33 tests (including partial saves of the type).

**PostgreSQL (written, not run):**
* `apps/deal_settings/tests/pg/test_pg_deal_types.py`: structure; 23505 and 23514; the delete trigger; identity UPDATEs refused (key, built-in flag in both directions, company); non-identity UPDATEs allowed; the key FK with the trigger disabled; concurrent seeding.
* `apps/deals/tests/pg/test_pg_deals.py`:
  * composite FK shape; partial index definition; trigger definition;
  * cross-company and key-mismatch 23503 on INSERT and on UPDATE;
  * checks; contract ↔ Retail Listing switches on existing deals, both invalid (old fields left) and valid (cleared in the same statement);
  * the guard trigger, with company, lead and `opened_at` each changed alone;
  * concurrent open inserts (the holder commits, then rolls back);
  * `deals.0001` reverse and reapply, and the refusal.

## 8. Unknowns and follow-ups

* L5 (above): the freeze policy for a finished deal's figures, dates and opener is an open owner decision.
* L6: `SlugField` creates unused plain and pattern indexes on `DealType.key` and `Deal.deal_type_key`. They are deliberately left unchanged in Phase 1.
* R5: whether Retail Listing is built-in in LEO [UNK]. It is seeded as built-in [PROP].
* R6: re-contracting behaviour [UNK].
* R9: how LEO displays a deal whose type was removed [UNK].
* Existing companies need `seed_default_deal_types --apply` after the migration is applied. This needs separate approval.
* The seat path's lead → company lock order should be realigned before a company-first lead writer arrives (design section 18.1).
