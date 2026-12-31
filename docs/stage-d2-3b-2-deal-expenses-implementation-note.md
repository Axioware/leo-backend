# Stage D2.3b-2: Deal Expenses and Profit foundation

Status: implementation and PostgreSQL validation complete. Frontend integration and the parity gaps in §9 are deferred.

Evidence labels:
* [LEO]: live LEO research.
* [INF]: inference from evidence.
* [PROP]: clone decision.
* [UNK]: unknown.

## 1. Scope

In scope:
* An `Expense` model on the Deal: Category, Amount and an optional Note.
* List, add, edit and delete endpoints.
* A calculated, read-only Profit, and the expense total.
* Both shown on the Lead Detail's `current_deal` and on the expense list.

Deferred, documented as parity gaps in §9:
* Buy and Hold recurring monthly expenses, their extra categories and monthly profit.
* Expense timeline entries.
* Expense dates, payees and paid / unpaid tracking.
* Frontend work.
* Retrades, transaction information and the closing lifecycle.

## 2. Data model

`apps/deals/models.py`, `Expense`:

| Field | Type | Notes |
|---|---|---|
| `company` | FK, PROTECT | Always the Deal's company. |
| `deal` | FK, PROTECT, `related_name="expenses"` | A Deal is never deleted, so its expenses never lose their Deal. |
| `category` | one of 10 keys, default `rehab` | [LEO] The categories and the Rehab default. |
| `amount` | `decimal(14,2)`, required, `>= 0` | The `>= 0` rule is [PROP], consistent with the other Deal figures. |
| `note` | text, default `""`, at most 2,000 characters | Optional [LEO]. The length limit is [PROP]. |
| `version` | positive integer | Concurrency counter for each expense [PROP]. |
| `created_at`, `updated_at` | timestamps | The list is ordered by `created_at`, then id. |

There is no date, payee, paid status, attachment or stored percentage [LEO: none observed].

The ten categories, in LEO's order, as key / label:

| Key | Label |
|---|---|
| `rehab` | Rehab |
| `holding` | Holding |
| `acquisition` | Acquisition |
| `marketing` | Marketing |
| `dispo` | Dispo |
| `closing_costs` | Closing costs |
| `commission` | Commission |
| `buyer_credit` | Buyer credit |
| `seller_credit` | Seller credit |
| `other` | Other |

## 3. Migration `deals.0003_expense`

It depends on `deals.0002` and `accounts.0003`, and is additive:
* the table, its three CHECKs (`deals_expense_category_valid`, `deals_expense_amount_non_negative` and `deals_expense_version_positive`) and the index `deals_expense_deal_idx`;
* the composite FK `deals_expense_company_deal_fk`, `(company_id, deal_id) -> deals_deal(company_id, id)`, so an expense can never point at another company's Deal;
* the trigger `deals_expense_guard` (BEFORE UPDATE), so an expense's company and Deal never change.

Deleting an expense is allowed [LEO: Delete]. The Deal guard is unchanged, so Deals still can't be deleted.

Reversal is refused while any expense exists.

Where it is applied:
* `leo_crm_test`: applied successfully by the PostgreSQL test harness.
* `leo_crm_dev`: not applied.
* No production database was accessed.

## 4. Endpoints

All are under `/api/v1/companies/{company_id}/leads/{lead_id}/deals/{deal_id}/`.

| Method and path | Permission | Notes |
|---|---|---|
| `GET expenses/` | `leads.view` | Any of the lead's Deals. Returns `{deal, expenses, expenses_total, profit}`. |
| `POST expenses/` | `leads.edit` | Add to the current Deal. Returns 201 with the full Lead Detail. |
| `PATCH expenses/{expense_id}/` | `leads.edit` | Takes `expected_version` (the expense's). Returns the full Lead Detail. |
| `DELETE expenses/{expense_id}/?expected_version=N` | `leads.edit` | Returns 200 with the full Lead Detail, so the total and Profit are current. |

The write endpoints return the full Lead Detail. This is [PROP], matching the D2.3b-1 Deal edits; a client gets the new expense list, total and Profit in one response.

Example `POST` body:

```json
{"category": "closing_costs", "amount": "2400.00", "note": "2% of contract"}
```

`category` may be left out, and defaults to `rehab`. `note` may be left out or null, which mean none.

Example of one expense in a response:

```json
{"id": "…", "category": "closing_costs", "category_label": "Closing costs", "amount": "2400.00",
 "note": "2% of contract", "version": 1, "created_at": "…", "updated_at": "…"}
```

`current_deal` and the list response add:
* `expenses`: the rows above;
* `expenses_total`: for example `"4599.99"`, and `"0.00"` with no expense;
* `profit`: for example `"10400.01"`, or `null`.

### Errors

All errors are `{"detail", "code"}`.

| Status | `code` |
|---|---|
| 400 | `invalid_request` (with `fields`), `unknown_field`, `expense_invalid` (service-level, for a non-HTTP caller) |
| 403 | `not_authorized`, `company_suspended` |
| 404 | `lead_not_found`, `deal_not_found`, `expense_not_found` |
| 409 | `expense_version_conflict` (with `current_version`), `deal_not_current` |

## 5. Authorization, locking and concurrency

Permissions follow D2.3b-1's Deal edit:
* Writes need `leads.edit`, so Admins and Users may change expenses and Read Only members may not.
* Listing needs `leads.view` and the lead's normal visibility rules.
* There is no new permission catalog entry, because none was evidenced.

Each write runs in one transaction, using the D2.3b-1 company-first lock order:
1. The company row `FOR SHARE`. A suspended company is refused.
2. The actor is re-read and `leads.edit` is re-resolved.
3. The lead row `FOR NO KEY UPDATE`.
4. The lead's Deal rows `FOR NO KEY UPDATE`. The Deal must be one of the lead's Deals and its current Deal.
5. For an edit or delete, the expense row `FOR UPDATE`. It must belong to that Deal, and its version must match.

These rules are [PROP]:
* Only the current Deal (the D2.3b-1 rule) can be written to.
* Each expense has its own version, so two people editing different rows never conflict, and adding needs no version.
* Expense changes don't change the Deal's or the lead's version.
* Expense changes write no timeline event; expense activity is deferred.

Expenses stay readable and editable whether the current Deal is open, cancelled or closed [LEO].

## 6. Profit

`profit = revenue - sum(expense.amount)`, calculated on every read. It is never stored, has no column, and can't be sent in any request; the Deal PATCH refuses it as `unknown_field`.

* With no Revenue, Profit is `null`, even when expenses exist. Expenses alone never produce a Profit, so in particular never a negative one.
* With a Revenue, Profit can be negative when the expenses exceed it [INF: the formula has no floor; LEO's display of a negative Profit is unobserved].
* Revenue keeps its D2.3b-1 meaning (the assignment fee) and stays editable only through the Deal PATCH.

## 7. Closing costs and Commission percentages (for the frontend)

The backend stores only the resulting amount. No percentage field exists [LEO: not observed as persisted].

| Category | What the form offers | How the amount is calculated |
|---|---|---|
| Closing costs | A suggested amount: 2% of the contract price. The user may type a percentage instead. | percentage / 100 × Buyer Price |
| Commission | An amount, or a percentage. No suggested amount is observed. | percentage / 100 × Buyer Price |

Not yet known, so for now these belong to the frontend: how the result is rounded to cents, and what happens when Buyer Price or the contract price is empty [UNK].

## 8. Lead Detail queries

Lead Detail prefetches every Deal's expenses in one extra query. A lead with no Deal adds no query. The count stays the same however many Deals or expenses there are.

The hand-off response, which is a Lead Detail, went from 48 to 49 queries on SQLite. The PostgreSQL cap is raised from 51 to 52; that number is expected but not measured.

## 9. Known parity gaps

* Buy and Hold recurring monthly expenses, the extra Buy and Hold categories in the manual, and monthly profit.
* Expense timeline entries.
* Expense dates, payees and paid / unpaid status.
* LEO's validation of negative amounts, its note length limit, and its percentage rounding [UNK].
* Whether LEO allows expenses on a Deal that is not the latest one [UNK]. The clone allows only the current Deal.
* Frontend work, retrades, transaction information and the closing lifecycle.

## 10. Tests

* `apps/leads/tests/test_deal_expenses.py`: 63 SQLite tests. They cover:
  * the categories, their order and the Rehab default;
  * add, list, edit and delete;
  * notes and amount precision;
  * validation and unknown fields;
  * permissions, a suspended company and company isolation;
  * expenses or Deals that belong to another lead;
  * cancelled and closed Deals, including the Cancelled gate;
  * every Profit case;
  * the OpenAPI schema.
* Updated existing tests:
  * `test_deal_handoff_h1.py`: the new `current_deal` fields and the one-extra-query rule;
  * `test_handoff.py`: the hand-off query cap.
* PostgreSQL tests (run and passing; results in §11):
  * New: `apps/deals/tests/pg/test_pg_expenses.py`, which covers the composite FK, the checks, the trigger, cancelled and closed Deals, and the `deals.0003` reverse and its refusal.
  * Updated for `deals.0003`:
    * `access/tests/pg`: `test_pg_migrations`, `test_pg_rollback` and `test_pg_schema`;
    * `deals/tests/pg/test_pg_deals`;
    * `leads/tests/pg/test_pg_leads_migrations`.

## 11. PostgreSQL validation

Final result: all seven PostgreSQL test files passed. **203 passed, 0 failed, no warnings.**

The seven files:
* `apps/access/tests/pg/`: `test_pg_migrations.py`, `test_pg_rollback.py` and `test_pg_schema.py`
* `apps/deals/tests/pg/`: `test_pg_deals.py` and `test_pg_expenses.py`
* `apps/leads/tests/pg/test_pg_leads_migrations.py`
* `apps/leads/tests/test_handoff.py`

Command: `DB_TEST_NAME=leo_crm_test pytest --ds=config.settings.test --reuse-db -p no:cacheprovider -W default -rfEs`

The first run had one failure, a stale pin in `test_the_tables_are_the_14_of_the_base_project_plus_access_teams_invitations_authn_blacklist_and_availability`: it still expected 58 tables and only `deals_deal` among the Deal tables.

The correction was test-only and limited to `apps/access/tests/pg/test_pg_migrations.py`:
* the expected table count changed from 58 to 59;
* the expected Deal tables changed to `["deals_deal", "deals_expense"]`;
* a D2.3b-2 comment was added.

A checksum comparison confirmed no other file changed during that correction. The corrected test then passed on its own before the full rerun.

The hand-off query cap of 52 on PostgreSQL held. The exact count was not recorded.

### Database identity and integrity

Verified before and after the rerun:

| Item | Value |
|---|---|
| Database | `leo_crm_test` |
| Host and port | `127.0.0.1:5433` |
| PostgreSQL | 18.6 |
| Database OID | 16689 |
| Role | `leo_crm_user` (OID 16384) |
| In recovery | false |
| Migrations applied | 64, including `deals.0003_expense` |
| Application tables | all empty, including `deals_expense` |
| Other sessions | none |
| Schema fingerprint, before and after the rerun | `c9786ff7be5de41de8dd3069f121440d` |

Verified backup, taken before the first run and not overwritten:
* File: `/home/axioware/leo-db-backups/leo_crm_test-pre-d23b2-20261231-200221.dump`
* SHA-256: `100d8d1d8a26585006e0f73b9f9bc8858b1209ab58ee20fb5da901881314c846`

### Other checks

* `manage.py check`: clean.
* OpenAPI validation with warnings treated as errors: passed.
* `git diff --check`: clean.
* Full SQLite suite: 3,946 passed, 762 skipped, 0 failed. It was not rerun after the PostgreSQL-only test correction.
