# Stage L1a — Leads, Contacts, Properties, Pipelines and Sources (implemented and validated)

Status: implemented and validated; committed in one local commit (not pushed); no migration applied to `leo_crm_dev`.
The L1a migrations were applied to `leo_crm_test` only, by the authorized PostgreSQL test runs.

Evidence labels used below: **Spec** (stated in the LEO specification documents in `docs/`),
**Inferred**, **Decision** (implementation decision, not verified LEO behaviour), **Unverified**
(needs live LEO verification). No live LEO or LEO-chatbot research was possible in this stage
(the browser tools were not available), so nothing here is "confirmed live".

## 1. Apps and models

| App | Models |
|---|---|
| `apps/pipelines` | `Board` (sales / operations, key, position, built_in, is_active), `Stage` (on one board; key, position, colour, built_in, is_protected, is_active) |
| `apps/sources` | `Channel` → `Vendor` → `Source` (UTM rule or list) |
| `apps/contacts` | `Contact` (11 kinds, must have a name), `ContactPoint` (phone / email; typed value kept, normalised value derived) |
| `apps/leads` | `Lead`, `Property`, `PropertyLien`, `LeadContact`, `LeadProperty`, `LeadSeat`, `LeadStageHistory`, `LeadEvent`, `LeadNote`, `Tag`, `LeadTag`, `LeadAttribution`, `LeadCounter` |

- **One Lead is the whole opportunity / deal card** for its whole life (approved decision; Spec: the
  lead record has a Deal panel and a duplicate phone "offers to open the deal"). No Deal model.
- `Lead`: per-company `number` (from `LeadCounter`, never reused), `board` + `stage`,
  `stage_entered_at`, `temperature` (hot / warm / cold / blank), `channel` / `vendor` / `source`, money
  figures `asking_price`, `last_offer`, `arv`, `cash_mao`, `rehab_estimate`, `novation_mao`,
  `list_price` (Decimal 14,2, non-negative), `created_by`, `version`, `archived_at`, `deleted_at`.
- `Lead.created_by` (`leads.0002`): the membership that created the lead through the API; NULL for
  system intake. It is attribution only: it fills no seat, carries no report credit, and seat
  changes never touch it. Shown on the lead detail as `created_by_id`.
- `Property`: about 40 typed columns (address, facts, values and tax, owner, loan). No JSON
  attributes field. Value lists for property type, garage, heating, etc. are free text (Unverified).
- `LeadContact` (role seller / co_owner / representative / other) and `LeadProperty`: exactly one
  primary per lead. `LeadSeat`: one person per (lead, role); roles sales, operations, tc,
  underwriter, manager.
- `LeadStageHistory` and `LeadEvent` are append-only (ORM guards plus a PostgreSQL trigger) and
  record the actor (api member / Django admin / system), with the same identity checks as the
  access change log.
- Soft deletion (`deleted_at`) is a **Decision**.

## 2. Tenant isolation

- Every table has `company`. Every reference between tenant tables is also a composite foreign key
  `(company_id, x_id) → x(company_id, id)` added by the migrations (26 of them, including the
  creator's `leads_lead_company_created_by_fk`), and `save()` refuses
  a mixed-company row first (`apps.common.models.check_same_company`).
- **Board and stage cannot disagree**: `(company_id, board_id, stage_id) → pipelines_stage(company_id,
  board_id, id)` on `leads_lead`, and the same for a history row's `to_stage`. A stage in use cannot
  be moved to another board either. `Lead.save()` refuses `stage_not_on_board` before that.
- API: the usual tenant rules (`get_tenant`): a non-member gets 404, a suspended company gets 403.

## 3. API (under `/api/v1/companies/{company_id}/`)

| Method and path | Permission | Behaviour |
|---|---|---|
| `GET boards/` | member | Boards filtered by `pipeline_sales.view` / `pipeline_operations.view`, stages in order |
| `GET boards/{id}/` | member | 404 `board_not_found` if hidden or another company's |
| `GET leads/` | `leads.view` | Visible leads only; `q`, `board`, `stage`, `vendor`, `temperature`, `archived`; 25 per page |
| `POST leads/` | `leads.create` | 201 full lead; 409 `duplicate_phone`; 200 for the add-property choice |
| `GET leads/{id}/` | `leads.view` | 404 `lead_not_found` if out of scope, deleted or another company's |

Create body: `first_name` (required; Spec: "only first name is required"), optional `last_name`,
`phone`, `email`, `street_address`, `city`, `state`, `postal_code`, `vendor`, `assign_to`,
`asking_price`, and `on_duplicate: "add_property"` with `duplicate_lead`. JSON only; unknown fields
refused; errors `{detail, code}` with `Cache-Control: no-store`.

## 4. Permissions and scope

- **One place decides visibility**: `apps/leads/scope.py` (`visible_leads`, `get_visible_lead`,
  `visible_ids`). List, detail, search, filters, duplicate reporting and add-property all go
  through it; no view, serializer or filter adds ownership conditions.
- `leads.scope` = all / own (Spec: "Every lead" / "Only their own leads").
- Own rule (**Decision**, approved): a lead is the member's own when the member **holds any seat on
  it, or created it** (`CREATOR_IS_OWNER`, on). `INCLUDE_UNASSIGNED_FOR_OWN` (off) would also show
  every unassigned lead. Both switches live in `scope.py` only, and the rule applies identically to
  list, detail, search, filters, duplicate reporting, add-property and every future nested or
  activity endpoint (they must start from `get_visible_lead`).
- **Creation-visibility safety net**: before `create_lead` returns (still inside its transaction) it
  asks `scope.visible_ids` whether the creating member can see the new lead. If not, it raises
  `lead_would_be_inaccessible` (400) and the whole transaction rolls back: lead, contact, contact
  points, property, links, stage history, events, seat and the counter row or increment. Under the
  current rule it never fires; it protects any future change of the own rule. System-actor
  creations (intake) have no viewer and are not checked.
- **Seat policy in one place**: `apps/leads/seats.py`. L1a allows only the Sales seat at creation
  (Spec: the New Lead form's "Assign to"; Lead Distribution "assigns the owning Sales rep"), for
  anyone with `leads.create` (Unverified whether LEO restricts this). The holder must be an active
  member with an active account, not Read Only (Inferred). All later seat changes raise
  `not_authorized` until L1b.

## 5. Duplicate handling

- Spec: "A duplicate phone offers to open the deal or add a second property." No "create anyway".
- Phones are normalised (`apps/contacts/phones.py`, **Decision**): US numbers to E.164; international
  only with a leading "+"; numbers with extensions, incomplete numbers or invalid NANP numbers are
  never normalised and so never matched. The typed value is always stored unchanged.
- A matching non-deleted lead in the company stops creation (409) and nothing is written. The
  response lists only the duplicates the member may see; an out-of-scope duplicate yields an empty
  list (Unverified what LEO shows).
- Add property: needs `leads.edit`, a visible lead that really has this number, and a street
  address; it adds the property (primary only if the lead had none), increments `version` and
  writes a `property_added` event.

## 6. Concurrency

- `create_lead` first locks the company's `LeadCounter` row (created on first use with
  `INSERT … ON CONFLICT DO NOTHING`, then `SELECT … FOR UPDATE`). Creations and duplicate checks for
  one company therefore run one after the other: numbers are consecutive and a concurrent second
  creation with the same phone sees the first and gets `duplicate_phone`. Other companies never
  wait. `@retry_on_deadlock` reruns the whole transaction.
- Any future writer that attaches a phone to a lead must take the same lock first.

## 7. Board provisioning

- Default boards and stages (Spec, "observed configuration" of the inspected workspace): Active
  Leads (7), On Market (3), Cold Leads (5), Dead Leads (3), Under Contract (15), Canceled & Stuck (5),
  Closed (1). New leads land in Active Leads → New Leads (Inferred).
- `provision_workspace` calls `seed_new_company_boards` (two INSERTs; the company is new and
  uncommitted, so no lock or read is needed). The Django admin and the backfill command use the
  idempotent `ensure_default_boards` (locks the company row, adds only boards whose key is missing,
  never changes an existing board or its stages).
- Backfill for existing companies: `manage.py seed_default_boards [--company SLUG] [--apply]`
  (dry run by default).
- Workspace creation went from 43 to 45 queries (two INSERTs: boards, stages). The pinned budget in
  `apps/authn/tests/test_workspace_create.py` is now **45** (approved). Tests prove that new-company
  seeding cannot duplicate boards or stages (the unique (company, key) constraint refuses a second
  copy) and that customised boards and stages (renamed, reordered, recoloured, deactivated, added)
  are left exactly as they are by `ensure_default_boards` and by the backfill command.

## 8. Migrations

`pipelines.0001`, `sources.0001`, `contacts.0001` (each depends only on `accounts.0003`) and
`leads.0001` (also on those three and the user model): 20 tables, 25 composite company keys, 2
board/stage keys, the `leads_append_only` function with 2 triggers. `leads.0001` refuses to reverse
while any stage history or lead event exists. Reversing `accounts.0003` now also reverses the four
L1a apps.

`leads.0002_lead_created_by` (depends only on `leads.0001`): the nullable `created_by_id` column,
the index `leads_lead_created_by_idx` (company, created_by) used by the own rule, and the composite
key `leads_lead_company_created_by_fk`. It refuses to reverse while any lead records a creator.
Django commits each migration separately, so reversing `leads` to zero with only creator-less leads
unapplies 0002 before 0001's guard refuses; reapplying 0002 restores the schema exactly (tested).

Applied to: `leo_crm_test` only (47 → 52 migrations, 31 → 51 tables). Not applied to `leo_crm_dev`.

## 9. Tests

- SQLite: 109 new tests (phones, contacts, boards and seeding including customised boards, lead
  models, creation and duplicates, read API and scope, creator attribution and the safety net).
  Full suite: 2,959 passed, 566 skipped, 0 failed.
- PostgreSQL (`leo_crm_test`, 127.0.0.1:5433, 18.6, OID 16689): 28 new tests (company keys
  including the creator's, board/stage keys, cross-company rejection, uniqueness and checks,
  append-only triggers, reverse and refusal of `leads.0001` and `leads.0002`, concurrent numbering,
  concurrent duplicate phone, add-property waiting, no cross-company waiting, the safety net rolling
  back a real transaction): 28 passed. Full suite: 566 passed, 0 failed.
- Existing PostgreSQL pins updated only for the new schema: migration and table counts, the
  composite foreign-key list, the trigger and function lists, the `accounts.0003` rollback plan and
  dropped tables, the access and teams rollback function lists, and `numeric(14, 2)` formatting in
  the column-type comparison (first decimal column in the project).

## 10. Unverified LEO behaviour

- Own scope: whether LEO shows "Only their own leads" members the leads they created, and unassigned
  leads in general. The creator rule is our decision.
- Seats: who may assign; whether Read Only members can hold seats; VA (listed in the specs as a
  sixth seat: "Sales, Operations, TC, Underwriter, Manager, VA") versus "five team seats" in the
  lead-record description; whether the Manager seat can hold several people (the Teams report
  speaks of "the lead's Managers seat").
- Default boards: the specs give two different Operations configurations (a 15-stage "Under
  Contract" board versus an 8-stage "Operations: Deals" board in a list totalling 32 stages); the
  15-stage version is seeded. "Under Contract, Pre Operation" is spelled with and without the comma.
  "The manual's default names differ in places."
- Contact roles: seller, co-owner and authorized representative come from our database design
  document, not from observed LEO screens; "other" is ours. Phone type values are not known.
- Channels: 17 fixed options plus a free-text "Other, type what it is…" entry (the 18th item);
  stored as `is_custom` channels.
- Duplicates: what LEO shows when the duplicate belongs to someone else's lead.
- Deletion: soft delete is our decision.

## 11. Remaining parity gaps

Lead editing (fields, money, version checks), stage moves with history and move gates, seat changes,
notes, tags, archive and delete, activity endpoint, contacts and properties CRUD, extra contacts and
liens, intake (webhooks, sources, attribution), distribution and claiming, board and stage settings,
the dev-database migration and backfill, then deals and operations, tasks, phone, automations and
reporting.
