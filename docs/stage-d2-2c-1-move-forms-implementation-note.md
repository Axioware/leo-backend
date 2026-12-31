# Stage D2.2c-1 — Move-form option storage, move-forms API and board gate hints (implemented)

Evidence labels (corrected in D2.2c-2 planning; see section 10):

* **[LEO]**: directly observed in the live LEO interface, or confirmed by visible Settings / help text.
* **[INF]**: reported by Leo Chat, inferred from observed behaviour, or a generalisation not independently verified.
* **[UNK]**: established neither by direct observation nor by reliable supporting evidence.
* **[CODE]**: confirmed in this clone's source code.
* **[PROP]**: a proposed implementation decision, not confirmed LEO behaviour.
* **[DOC]** / **[DOCUMENTED]**: stated in the supplied specification documents. It is supporting evidence, not live observation.

## 1. Scope

D2.2c-1 is the read-only foundation for gated move workflows:

1. Company-owned storage for the move-form option lists (cold reasons, dead reasons, cancellation
   categories and reasons), seeded for new companies and backfillable for existing ones.
2. `GET /api/v1/companies/{company_id}/move-forms/`, the read-only form definitions.
3. Read-only gate hints on the board overview's columns and hand-off column.

**Not in scope:** workflow submissions, Deal creation, deal types, the hand-off seat assignment,
campaign or bot controls, settings UIs for the option lists, and frontend changes. **Every gate is
still unsupported:** the move endpoint refuses every gated move exactly as before (`gates.check` is
unchanged in behaviour and remains the authority).

## 2. Architecture decisions

| Decision | Reason |
|---|---|
| New app `apps/deal_settings` (LEO "Settings, Deals") | Keeps the `leads` migration chain (and its pinned PostgreSQL rollback tests) untouched; deal types join it later. |
| Three small tables, not a generic option framework | Flat cold / dead lists and a two-level cancellation tree are all the requirements need. |
| `deal_settings.0001` depends on `accounts.0003` only | Same precedent as `availability.0001`: a minimal dependency keeps rollbacks of later migrations from reversing this app. |
| One shared gate rule, `gates.gate_into` | `gate_for` (the move service) and the board hints call the same function, so a hint cannot disagree with the service. |
| Hints carry only `{key, supported}` | No `requires` list or internal fields are exposed. The service decides. |

## 3. Models (`apps/deal_settings/models.py`, migration `deal_settings.0001_initial`)

| Model | Fields | Constraints |
|---|---|---|
| `MoveReason` | company, kind (`cold`/`dead`), key, label, position, is_builtin, is_enabled, timestamps | unique (company, kind, key); unique (company, id); kind valid; key non-empty; label trimmed and non-empty; index (company, kind, position) |
| `CancellationCategory` | company, key, label, position, is_builtin, is_enabled, timestamps | unique (company, key); unique (company, id); key non-empty; label trimmed; index (company, position) |
| `CancellationReason` | company, category, key, label, position, requires_note, is_builtin, is_enabled, timestamps | unique (category, key); unique (company, id); key non-empty; label trimmed; index (category, position); **composite FK** `(company_id, category_id) -> cancellationcategory(company_id, id)` (`deal_settings_creason_company_category_fk`) |

* `key` is a stable machine identity that never changes, and `label` may be renamed, like boards and stages.
* `is_enabled` is LEO's Disable for **cancellation categories and reasons only** [DOC][LEO]. Cold and dead reasons have Net/Excluded settings and no Disable [LEO]: on `MoveReason`, `is_enabled` is an internal column that nothing sets (see section 9).
* `requires_note`: the specification says "Other, needs a note" [DOC]. That LEO refuses an "Other" cancellation without a note was not tested live [INF].
* `CancellationReason.save()` refuses a category of another company (`check_same_company`). PostgreSQL refuses it too, through the composite FK.
* **Not modelled yet:**
  * the cold and dead reasons' Net/Excluded setting [DOC][LEO] and the dead reasons' re-engagement setting [DOC];
  * deal types, which come with the hand-off;
  * campaign and bot settings.

**Migration:** additive. It creates three tables, their constraints and indexes, and the composite FK through `RunSQL`, which drops it in reverse. It seeds no data. The reverse drops the tables. They hold configuration, not audit history, so no reverse guard is needed. The migration was hand-written: `makemigrations` was not run. An in-process autodetector comparison found no differences between the models and the migration files.

## 4. Seeded defaults (`apps/deal_settings/defaults.py`)

* **Cold reasons** [DOCUMENTED][LEO]: Low equity, Price too high, Not ready.
* **Dead reasons** [LEO]: 18, in the live order: the specification's 17 [DOC], then Contract Cancelled.
* **Cancellation** [DOCUMENTED]:
  * Underwriting: Overestimated ARV / List Price; Underestimated Rehab Budget; Other (note).
  * Seller Issues: Seller backed out / Ghosted us (one combined reason [LEO]); Seller owes too much; Other (note).
  * **Title Issues: no reasons.** It is documented "(empty)", so none are invented.
  * Seller Not Disclosing: Seller misled us on condition; Seller was unaware of condition; Other (note).
* **Resolved discrepancy (D2.2c-1a):** "Contract Cancelled" is absent from the specification but was observed live [LEO]. It is now seeded as the 18th dead reason; `UNRESOLVED_DEAD_REASONS` is removed.

**Seeding rules:**
* `ensure_default_move_options` locks the company row (`FOR NO KEY UPDATE`) and retries on deadlock. It only adds missing options by key:
  * a missing cold or dead reason;
  * a missing category, together with its default reasons.
* It never re-adds a reason to an existing category (as boards never get stages re-added), and never renames, reorders, re-enables, disables or deletes anything.
* `seed_new_company_move_options` does three bulk inserts with no lock and no read, inside `provision_workspace`'s transaction.
* `ensure_default_move_options` is also called by the Django admin when a company is created there.
* `manage.py seed_default_move_options [--company SLUG] [--apply]` is the backfill. It is a dry run unless `--apply`, and covers every company whatever its status. **It has not been run on any database.**

## 5. `GET move-forms/`

* Requires `leads.view`, and runs through the standard tenant checks: non-member 404, suspended company 403, anonymous 401.
* The response is `Cache-Control: no-store`. The endpoint is read only: other methods return 405.
* It costs four queries for the options, whatever the number of options.

```json
{
  "gates": [
    {"key": "under_contract", "supported": false, "refusal_code": "move_form_unavailable", "form": null},
    {"key": "cold", "supported": false, "refusal_code": "move_form_unavailable", "form": {"fields": [
      {"name": "reason", "type": "choice", "required": "yes", "required_when": null,
       "otherwise_required": null, "depends_on": null,
       "options": [{"id": "…", "key": "low_equity", "label": "Low equity", "parent_id": null,
                    "requires_note": false, "requires_reason": false}, "…"]}
    ]}},
    {"key": "dead", "supported": false, "refusal_code": "move_form_unavailable", "form": {"fields": [
      {"name": "reason", "type": "choice", "required": "yes", "…": "…"},
      {"name": "note", "type": "text", "required": "no", "options": null, "…": "…"}
    ]}},
    {"key": "cancelled", "supported": false, "refusal_code": "move_form_unavailable", "form": {"fields": [
      {"name": "category", "type": "choice", "required": "yes",
       "options": [{"key": "underwriting", "label": "Underwriting", "requires_reason": true, "…": "…"},
                   {"key": "title_issues", "label": "Title Issues", "requires_reason": false, "…": "…"}, "…"]},
      {"name": "reason", "type": "choice", "required": "conditional", "depends_on": "category",
       "required_when": {"field": "category", "option_flag": "requires_reason"}, "otherwise_required": "no",
       "options": [{"key": "other", "label": "Other", "parent_id": "<Underwriting id>", "requires_note": true}, "…"]},
      {"name": "note", "type": "text", "required": "conditional",
       "required_when": {"field": "reason", "option_flag": "requires_note"}, "otherwise_required": "no"}
    ]}},
    {"key": "pre_operation_hold", "supported": false, "refusal_code": "pre_operation_hold_off", "form": null},
    {"key": "comping", "…": "form null"}, {"key": "offer_ready", "…": "form null"}, {"key": "offers_made", "…": "form null"}
  ]
}
```

**Field rules:**
* Requiredness is one of `yes`, `no`, `unknown` or `conditional`. Since D2.2c-1a no published field is `unknown` [CODE]. The published values are an implementation decision [PROP] built on research that is mostly inference: no incomplete form was submitted live.
  * cold reason, dead reason and cancellation category are `yes` [INF]: Leo Chat described the refusal, and no incomplete live submission was tested;
  * the dead note is `no` [LEO]: the visible note field is optional;
  * the cancellation reason is `conditional`: required when the chosen category's `requires_reason` is true [INF], otherwise `no`. Title Issues has no reason step [LEO];
  * the cancellation note is `conditional`: required when the chosen reason's `requires_note` is true ("Other") [DOC][INF], otherwise `no`. The note field appears conditionally [LEO].
* Every option carries `requires_note` and `requires_reason` (the latter added in D2.2c-1a) [CODE]. `requires_reason` is true for a category with at least one enabled reason: a clone generalisation of "Title Issues has no reason" [INF][PROP].
* In LEO, Move lead stays enabled while the form is incomplete [LEO]. The published requiredness therefore describes what the clone's server will enforce [PROP], not a disabled button.
* Changing the cancellation category clears the selected reason and note [LEO].
* The cold form has no note [LEO].
* A cancellation reason's `parent_id` is its category's id. Title Issues has no reason, because none are invented.
* Only enabled options are listed, ordered by position, then label, then key. A disabled category also hides its reasons [CODE]. That LEO hides disabled cancellation options from its move forms is [INF].

**Never published:**
* campaign or bot controls;
* field labels and validation messages (LEO's wording is [UNK]);
* disabled cancellation categories and reasons ([INF] that LEO hides them).

**Published without a form (`form: null`):**
* `under_contract` (needs deal types, the deal record and the hand-off assignment);
* `pre_operation_hold` (no setting is modelled, and the prompt is unobserved [UNK]);
* `comping`, `offer_ready` and `offers_made` (future scope [LEO]).

**`supported` is `false` for every gate.** A readable form never makes a gate passable.

## 6. Board gate hints (`board.overview`)

The changes are additive. Each column gains two hints:
* `move_gate`: the gate for moving here from another column of this board;
* `entry_gate`: the gate for moving here from another board, which is the path for the lead page's stage picker.

The hand-off column gains `entry_gate`: the gate of a hand-off. A hand-off moves the lead from another board onto the Operations source board's first stage, Under Contract ([LEO]: "after the handoff the deal is in Operations, Under Contract"). The hint is `gates.gate_into(source board, its first stage, cross_board=True)`, which gives `under_contract`.
* The first stage is loaded in the board's existing stage query, so the hint costs no extra query.
* If the source board has no stages, there is nowhere to land and the hint is null.
* The hand-off column has no `move_gate`: it is not a stage of this board and not a drop target (D2.2b).
* A Sales-only member (no Operations permission) gets the same hint.

Each hint is `{"key", "supported"}` or `null`. Every hint, the hand-off's included, is computed from `gates.gate_into` without any extra query; the overview stays within its D2.0 cap.

| Board | Hints |
|---|---|
| Active Leads | Due Dilligence comping; Offer Ready offer_ready; Offers Made offers_made; Under Contract, Pre Operation pre_operation_hold (both hints); hand-off `entry_gate` under_contract |
| Cold Leads / Dead Leads / Under Contract | `move_gate` null on every column; `entry_gate` cold / dead / under_contract |
| Canceled & Stuck | Cancelled: cancelled (both hints); other columns none |
| Under Contract "Cancel" stage | not gated (UNRESOLVED in `gates.py`) |

A test moves a lead into every column of every board, from inside the board and from another board. It checks that the move service refuses exactly what each hint announces, with the matching 409 code and gate key. A second test hands off a lead from every Active Leads column and checks that each attempt gets the hand-off hint's gate.

## 7. Tests

| File | What it covers |
|---|---|
| `apps/deal_settings/tests/test_defaults.py` (new, 23 tests) | the lists and their order, including the 18 dead reasons with Contract Cancelled last and the combined Seller Issues reason; an earlier-seeded company gaining Contract Cancelled while its Seller Issues reasons are untouched; Title Issues empty; idempotence; custom options surviving repeated seeding; missing options added; no reason re-added to an existing category; company isolation; cross-company category refused; unique and check constraints; new-company seeding; provisioning and admin hooks; the backfill command |
| `apps/leads/tests/test_move_forms.py` (new, 34 tests) | shape; unsupported gates and their refusal codes; forms only for cold, dead and cancelled; requiredness (each live rule, none `unknown`, Title Issues needs no reason, only Other needs a note, the dead note optional, the `requires_reason` derivation); no campaign or bot; options and order; category and reason relationship; disabled and renamed options; empty company; isolation; permissions (404 / 403 suspended company / 403 / 401 / 405); flat query count; board hints; hint and move-service agreement, including the hand-off from every Active Leads column and for a Sales-only member; overview query cap; OpenAPI |
| `apps/deal_settings/tests/pg/test_pg_deal_settings.py` (new, 4 PostgreSQL tests; passed on `leo_crm_test` before D2.2c-1a, the per-company count pin since changed 20 → 21 and not re-run) | composite FK structure (name, tables, ordered columns, MATCH SIMPLE, not deferrable, validated, ON DELETE / ON UPDATE NO ACTION) and refusal; unique and check constraints at the database level; idempotent seeding |
| `apps/leads/tests/test_board_api.py` | the overview column and hand-off shape now include the hints |
| `apps/authn/tests/test_workspace_create.py` | query pin 45 → 48 (three bulk inserts of default options) |
| `apps/access/tests/pg/test_pg_rollback.py`, `test_pg_migrations.py` (**not run**) | `deal_settings.0001` now appears in the `accounts.0002` reversal plan (computed offline from the migration graph) and in the application-order check |

## 8. Open questions

* Exact validation wording and where LEO places its errors [UNK].
* Disabled-option behaviour in the move forms: hiding disabled cancellation options is not directly observed [INF]; disabled options staying on existing leads [INF].
* What automatically happens after a plain Dead move, and after a Cancelled move [UNK].
* Whether `requires_reason` should follow enabled reasons (the clone's rule [INF][PROP]) or something else when a company adds reasons to Title Issues or disables every reason of a category. Beyond that inference, the behaviour is [UNK].
* The workspace's selected re-engagement setting [UNK].
* The deal-type list (including Retail Listing's built-in status) is deferred to the hand-off milestone.

## 9. Research alignment (D2.2c-1a)

Labels as in the header (corrected in section 10). Statements made by Leo Chat are [INF], never [LEO].

* **Dead reasons: 18** [LEO], in this order: Sold, Not Selling, Listed, Wrong Number, Non Seller, Spam, Not Motivated, Price Too High, Unresponsive, Duplicate, Out of Market, Seller Backed Out, Underwriting, Title Issues, Opted Out, No Equity, Mobile Home on Leased Land, Contract Cancelled.
* **Contract Cancelled:** the specification lists 17 [DOC]; live observation shows the 18th [LEO]. The earlier discrepancy is resolved in favour of the live list.
* **Seller Issues:** one combined reason, "Seller backed out / Ghosted us" [LEO], key `seller_backed_out_ghosted_us`. It replaces the two separate defaults.
* **Net/Excluded versus Disable:** cold and dead reasons have Net/Excluded settings and no Disable [LEO]; cancellation categories and reasons have Disable [DOC][LEO]. Net/Excluded is not modelled yet.
* **Requiredness** [INF]: cold reason, dead reason and cancellation category are required; the cancellation reason is required except for Title Issues; an "Other" cancellation reason requires a note. No incomplete form was submitted live. **Field structure** [LEO]: every other cancellation reason (and Title Issues) shows an optional note; the dead note is optional; cold has no note.

**Existing data.** The seeder only adds what is missing. A company seeded with the earlier defaults would gain "Contract Cancelled" on the next `ensure_default_move_options` run. Its Seller Issues category would keep its two separate reasons: the seeder never merges, renames or deletes, and a test pins this. No data transformation or migration was written. At the time of this change no company had move options in any database: `leo_crm_test` held no company, and `leo_crm_dev` does not have the `deal_settings` tables.

**`MoveReason.is_enabled`.** Nothing writes it: there is no write API, no admin registration, and the seeder never sets it, so it stays at its default, true. Its only reader is the move-form option query, which would skip a false row. It is safe to keep as an internal technical column. Dropping it, or replacing it with the Net/Excluded setting, is a later schema decision; no schema change was made.

## 10. Evidence-label corrections (D2.2c-2 planning)

The D2.2c-1a pass labelled every item of the research summary [LEO]. Some of them came from Leo Chat or are inferences, so they are relabelled here. No item was upgraded, and no code changed. The docstrings in `apps/leads/move_forms.py` and `apps/deal_settings/defaults.py` still carry the D2.2c-1a [LEO] labels for requiredness; correcting them is a separate, docstring-only change.

| Item | Label |
|---|---|
| The 18 dead reasons, their displayed order, Contract Cancelled last | [LEO] |
| Seller Issues' combined reason "Seller backed out / Ghosted us" | [LEO] |
| Cold and dead reasons have Net/Excluded settings, not Disable | [LEO] |
| Only cancellation categories and reasons have Disable | [LEO] |
| The observed form structures, visible labels, placeholders, defaults and conditional fields | [LEO] |
| Changing the cancellation category clears the selected reason and note | [LEO] |
| Move lead stays enabled while a form is incomplete | [LEO] |
| Visible Settings / help text describing bot behaviour and the available configuration choices | [LEO] |
| Cold reason required (refused without one) | [INF] (Leo Chat; no incomplete live submission tested) |
| Dead reason required (refused without one) | [INF] |
| Cancellation category required | [INF] |
| Cancellation reason required when the category has reasons | [INF] |
| "Other" requires a note | [INF] (the specification also states it [DOC]) |
| Disabled cancellation options hidden from move forms | [INF] |
| Disabled options remaining on existing leads | [INF] |
| Disabled reasons hidden while existing leads keep them | [INF] |
| Bot-related reason restrictions, and whether only the bot action is refused | [INF] |
| Automatic moves into Sold or Not Selling use that column's own reason | [INF] |
| Automatic moves into Cold proceed without a reason, or use the rule's reason | [INF] |
| Bulk moves cannot move leads into Cold | [INF] |
| A category requires a reason whenever it has at least one enabled reason (clone generalisation) | [INF][PROP] |
| Exact validation wording; live placement and persistence of errors | [UNK] |
| Automatic behaviour for plain Dead or Cancelled moves | [UNK] |
| The workspace's selected re-engagement setting | [UNK] |
| Behaviour when custom reasons are added to Title Issues, beyond the inference above | [UNK] |
