# Stage D2.3b-1: Deal and Acquisitions editing foundation

Status: implemented. Validated on SQLite and with targeted PostgreSQL tests on `leo_crm_test`.

Evidence labels:
* [LEO]: live LEO research.
* [OWNER]: owner decision.
* [INF]: inference from evidence.
* [PROP]: clone decision.
* [UNK]: unknown.

## 1. Scope

In scope:
* The latest Deal is shown on the Lead page whatever its status.
* A Deal edit endpoint covering Buyer Price, Revenue, Deal type and Under contract date.
* One atomic Acquisitions save covering the 12 LEO fields.
* A stored Offer %.
* A calculated Under MAO.

Out of scope, deferred to D2.3b-2 or later:
* Expenses and Profit.
* Retrades.
* Transaction details and timeline milestone dates.
* Files and contracts.
* The closing gate and the Closed (pending close out) stage.
* Conversation filtering.
* Pipeline History.
* All frontend work.

## 2. Data model

| Field | Model | Type | Notes |
|---|---|---|---|
| `buyer_price` | Deal | money, nullable, `>= 0` | Stored on its own [LEO]. The `>= 0` rule is [PROP]. |
| `revenue` | Deal | money, nullable, `>= 0` | Stored on its own [LEO]. The `>= 0` rule is [PROP]. |
| `under_contract_on` | Deal | date, nullable | An editable business date, separate from the immutable `opened_at` [LEO]. |
| `offer_pct` | Lead | `decimal(9,3)`, nullable | A percentage of ARV, never calculated [LEO]. No range rule; see §8. |

When an Under Contract hand-off creates a Deal, it sets `under_contract_on` to the date of `opened_at` in the company's time zone [PROP].

The scheduled closing date stays `scheduled_closing_date`. No actual-close date was added [LEO].

Asking price and Novation MAO stay on the Lead (`asking_price`, `novation_mao`). Additional Details (`PATCH .../leads/{id}/`) and Acquisitions write the same columns, so the two paths always agree [LEO].

## 3. Migrations

**`deals.0002_deal_editing`** depends on `deals.0001` and `accounts.0003`. It:
* adds the three Deal columns and the two non-negative CHECKs;
* backfills `under_contract_on` from `opened_at` in each company's time zone, using UTC when the zone is invalid;
* replaces `deals_deal_guard` (more in §4).

Its reverse restores the original guard byte for byte. Reversal is refused while any Deal holds a buyer price, a revenue or an under contract date.

**`leads.0006_lead_offer_pct`** depends on `leads.0005`. It adds `offer_pct`. Reversal is refused while any lead holds a value.

Both migrations were applied to `leo_crm_test` by the PostgreSQL test harness. They have not been applied to `leo_crm_dev`.

## 4. The trigger change and the protections kept

`deals_deal_guard` no longer refuses changing `deal_type_id` or `deal_type_key` on a cancelled or closed Deal. LEO allows the type to change after cancel or close [LEO].

Every other protection is unchanged:
* Deal rows are never deleted.
* `company_id`, `lead_id`, `opened_at` and `opened_by_id` are immutable.
* A cancelled or closed Deal keeps its status and its `cancelled_at` / `closed_at`.
* The composite FK `(company_id, deal_type_id, deal_type_key)` still ties the key to the type row.
* `deals_deal_fields_by_type` still holds.
* There is still at most one open Deal per lead.

## 5. The current Deal

`current_deal` is the lead's open Deal. With no open Deal, it is the most recently opened Deal, whether cancelled or closed. Ties are broken by `created_at`, then by id.

Its consumers:
* `LeadDetailSerializer.current_deal`, via `current_deal_of`, which uses the `deal_list` prefetch.
* The Deal edit endpoint and the Acquisitions endpoint, which lock the lead's Deals and apply the same rule.

The hand-off and the Cancelled gate still find the open Deal directly, so their behaviour is unchanged.

`current_deal` gains these fields:
* `buyer_price`, `revenue` and `under_contract_on`;
* `cancelled_at` and `closed_at`;
* `version`;
* `under_mao`.

Lead Detail gains `offer_pct`.

**Under MAO** is calculated and never stored:
* MAO is Novation MAO when the Deal type is Novation and Novation MAO is set; otherwise it is Cash MAO.
* Under MAO is MAO minus the contract price.
* It is null when either value is missing. Listing Deals have no contract price, so they always get null.

Using Novation MAO for Novation Deals and Cash MAO for every other type, including as the fallback, is [INF]. It is based on one live example and needs a second one to confirm.

## 6. Endpoints

Both endpoints need `leads.edit` (Admin or User; Read Only is refused). Both return the full Lead Detail.

### `PATCH /api/v1/leads/{lead_id}/deals/{deal_id}/`

```json
{"expected_version": 3, "buyer_price": "180000.00", "revenue": "12500.00",
 "deal_type": "<deal type uuid>", "under_contract_on": "2026-03-04"}
```

* Every field except `expected_version` is optional. `null` clears a value.
* The lead version is not incremented [PROP].
* The Deal version goes up by one.
* A `deal_updated` event records `{deal, changes: {field: {old, new}}}`.

### `PATCH /api/v1/leads/{lead_id}/acquisitions/`

```json
{"expected_version": 7, "deal_expected_version": 3,
 "contract_price": "150000.00", "projected_fee": "10000.00", "asking_price": "175000.00",
 "last_offer": "140000.00", "deal_type": "<deal type uuid>", "arv": "250000.00",
 "cash_mao": "160000.00", "rehab_estimate": "30000.00", "novation_mao": "190000.00",
 "offer_pct": "64.000", "list_price": null, "under_contract_on": "2026-03-04"}
```

* The UI's "Under contract price" is `contract_price` on contract Deals and `listed_at` on listing Deals. Sending the field that does not match the type is refused unless it is null.
* "Rehab costs" is `rehab_estimate`.
* `deal_expected_version` is required whenever a Deal field is sent.
* Lead fields are written once, with one version increment and `lead_updated`. Deal fields are written as described above.

### Errors

All errors are `{"detail", "code"}`.

| Status | `code` |
|---|---|
| 400 | `unknown_field` (any protected field), `deal_expected_version_required`, `deal_edit_invalid` (with `fields`), `option_not_found`, `option_disabled` |
| 403 | `not_authorized`, `company_suspended` |
| 404 | `lead_not_found`, `deal_not_found` |
| 409 | `version_conflict` (lead), `deal_version_conflict` (with `current`), `no_deal`, `deal_not_current` |

Deal type rules:
* A removed or foreign type gets `option_not_found`.
* A disabled type gets `option_disabled`, unless it is already the Deal's type.
* Changing between a contract type and a listing type moves the price and the sent-on date to the matching field [PROP].

## 7. Atomicity and concurrency

Each request runs in one transaction, using the gated move's company-first lock order:
1. The company row `FOR SHARE`.
2. The actor is re-read and `leads.edit` is re-resolved.
3. The lead row `FOR NO KEY UPDATE`.
4. The lead's Deal rows `FOR NO KEY UPDATE`.
5. Both version checks and every validation.
6. The writes.

Nothing is written until every check passes, so a stale version or an invalid field saves none of the 12 fields.

## 8. Unresolved LEO questions

* Offer % range at save time: LEO's minimum, maximum or rounding are [UNK]. None is enforced.
* The Under MAO fallback for non-Novation types and for a Novation Deal without a Novation MAO is [INF].
* Whether LEO moves the price when the type changes between contract and listing is [PROP].
* The non-negative Buyer Price and Revenue rule is [PROP].
* Setting `under_contract_on` at hand-off is [PROP].
* Whether a Deal-only edit should increment the lead version is [PROP]; it does not.

## 9. Tests

* `apps/leads/tests/test_deal_editing.py` covers everything in this note on SQLite.
* `test_deal_handoff_h1.py` and `test_handoff.py` were updated for the new current-Deal rule.
* Full SQLite suite: 3,883 passed, 749 skipped (PostgreSQL only), 0 failed.
* These PostgreSQL tests were updated for the two new migrations and the relaxed guard:
  * `access/tests/pg`: `test_pg_migrations`, `test_pg_rollback` and `test_pg_schema`;
  * `deals/tests/pg/test_pg_deals`;
  * `leads/tests/pg/test_pg_leads_migrations` and `test_pg_contact_migrations`.
* Targeted PostgreSQL run of those six files on `leo_crm_test` (127.0.0.1:5433, PostgreSQL 18.6, database
  OID 16689), with a verified backup taken first: 92 passed, 0 failed, no warnings.
  * The first run had 1 failure, in `test_reverse_stops_at_deals_0001_while_a_deal_exists`. That test had not
    been updated for the new reverse order. It was fixed in the test only and passed on the rerun.
* The full PostgreSQL suite has not been run for this stage.
