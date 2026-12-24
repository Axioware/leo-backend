# Stage L1b-4a.1 — Contact Foundation

Status: implemented and validated. SQLite: 3,246 passed / 622 skipped. PostgreSQL 18.6
(`leo_crm_test`, 127.0.0.1:5433): 622 passed, including the 17 new tests. With approval, the test
run applied `contacts.0002` and `leads.0003` to `leo_crm_test` only. `leo_crm_dev` is untouched.

Evidence labels: **LEO-observed** (seen in the live LEO UI), **Leo Chat** (confirmed by LEO's
built-in assistant), **Manual** (LEO help docs), **Inferred**, **Decision** (our implementation
choice), **Unknown**.

## 1. Model changes

### Contact (`apps/contacts/models.py`)
- New field `version` (positive integer, starts at 1) with a check constraint
  `contacts_contact_version_positive`. It goes up only when a person-level field really changes.
- The naming rule is replaced: `contacts_contact_has_a_name` → `contacts_contact_has_a_name_v2`.
  A person needs a first name **or** a last name. A record with only a company name is allowed only
  for the kinds `title_company` and `attorney` (`COMPANY_ONLY_KINDS`).
  - First name only, last name only, or both: LEO-observed.
  - Company-only records just for title companies and attorneys: **Decision**. LEO's exact rule is
    Unknown.
- Kept as they were: company isolation, soft deletion (`deleted_at`), notes, the `ContactKind`
  values.

### LeadContact (`apps/leads/models.py`)
- New `side` field: `buyer`, `seller`, `both`, or empty.
- New `label` field: optional, at most 60 characters, trimmed.
- New constraints:
  - `leads_lc_role_valid`
  - `leads_lc_side_valid`
  - `leads_lc_side_only_for_roles`: a side can be set only for realtor, title and attorney.
  - `leads_lc_label_trimmed`
- Kept: one link per (lead, contact), at most one primary per lead (partial unique index), and the
  company-scoped composite foreign keys.

## 2. Roles (`apps/leads/constants.py`)

| Group | Value | Label |
|---|---|---|
| Seller Contacts | `seller` | Seller |
| Seller Contacts | `family` | Family or friend |
| Dispo Database | `realtor` | Realtor |
| Dispo Database | `title` | Title co. |
| Dispo Database | `buyer` | Buyer |
| Dispo Database | `attorney` | Attorney |
| Dispo Database | `photographer` | Photographer |
| Dispo Database | `repairs` | Repairs |
| Dispo Database | `jv` | JV partner |
| Dispo Database | `other` | Other |

- The role list and labels are LEO-observed. Roles are fixed per company: Inferred.
- A side is shown for Realtor and Title co. (LEO-observed). The Manual also mentions Attorney, so
  attorney is allowed too: Decision.
- Legacy roles: `co_owner` becomes `family` and `representative` becomes `other` (approved mapping).
- When a person is created through a deal, the role sets the person's kind (`KIND_FOR_ROLE`):
  - seller and family → `seller`
  - title → `title_company`
  - every other role → the kind with the same name

  This is a Decision.

## 3. Relationship and primary-contact rules

- A person (Contact) can be linked to many deals. A LeadContact holds that person's role, side,
  label, primary flag and position on one deal. LEO-observed.
- A person has one role per deal; the database enforces it with unique (lead, contact).
  Several people can share a role. LEO-observed.
- At most one primary per deal; the database enforces it.
- Any role can become primary, and switching the primary doesn't change anyone's role.
  Approved decision.
- The first seller added to a deal with no primary becomes primary automatically. Other roles never
  become primary automatically. Approved decision.
- A primary contact can't be removed (`409 primary_contact_locked`). Make someone else primary
  first; the former primary can then be removed. Approved decision.
- `is_primary: false` isn't accepted on its own (`cannot_unset_primary`). Primary changes only by
  promoting another contact. Decision.
- Removing a contact deletes only the link. The person and their history stay. LEO-observed.
- Legacy deals that have no primary are left that way. No primary is invented.

## 4. Permissions

| Action | Requirement |
|---|---|
| List a deal's contacts | `leads.view` and the deal is visible to the actor |
| Add, edit link, remove, switch primary | `leads.edit` and the deal is visible |
| Edit a shared person | `leads.edit` and the deal the request goes through is visible |

- Read Only members have no `leads.edit`, so every write returns 403.
- An actor can edit a shared person through any deal they can see, even if the person is also on
  deals they can't see. This is the approved LEO-parity decision. Safeguards:
  - The response contains only the person and their contact points.
  - The `contact_updated` event is written to the entry deal only, so the activity timelines of
    hidden deals are untouched.
  - Hidden deals' versions don't change.
- Deal visibility rules (scope, seats, creator) are unchanged.
- Leads, links or contacts that belong to another company or are out of scope return 404, never 403.
- Linking an existing person by `contact` id needs only `leads.edit`, with a same-company,
  not-deleted check. Contact search is deferred. Decision.

## 5. Versioning and concurrency

- **Deal-level writes** (add, edit link, remove, switch primary):
  - require `expected_version` of the lead;
  - lock the lead with `FOR NO KEY UPDATE`, then the link rows;
  - increase the lead version by 1 only when something actually changes.
- **Person writes**:
  - require `expected_contact_version`;
  - take a `FOR SHARE` lock on the link, then lock the contact with `FOR NO KEY UPDATE`;
  - take no lock on any lead, so a person edit doesn't wait for, or block, lead edits;
  - leave every lead's version unchanged.
- **Conflicts and failures:**
  - A stale version returns 409 with `current_version`. The codes are `version_conflict` (lead)
    and `contact_version_conflict` (person).
  - A request that changes nothing writes nothing and returns `changed=false`.
  - Every write runs in one transaction, so a failed event insert rolls back the whole operation.
  - Deadlocks are retried with the existing `retry_on_deadlock` helper.

## 6. API

All paths are under `/api/v1/companies/{company_id}/`.

| Method | Path | Body | Success |
|---|---|---|---|
| GET | `leads/{lead_id}/contacts/` | none | 200 `{lead_version, contacts[]}` |
| POST | `leads/{lead_id}/contacts/` | `expected_version, role, side?, label?` plus **either** `contact` (UUID) **or** `person{first_name,last_name,company_name,notes}` | 201 `{lead_version, contacts[]}` |
| PATCH | `leads/{lead_id}/contacts/{link_id}/` | `expected_version` plus any of `role, side, label, is_primary` | 200 `{lead_version, contacts[]}` |
| DELETE | `leads/{lead_id}/contacts/{link_id}/?expected_version=N` | none | 200 `{lead_version, contacts[]}` |
| PATCH | `leads/{lead_id}/contacts/{link_id}/person/` | `expected_contact_version` plus any of `first_name, last_name, company_name, notes, kind` | 200 person |

- Each item in `contacts[]` has `id, role, side, label, is_primary, position` and
  `contact{id, version, kind, first_name, last_name, company_name, notes, points[]}`.
  `points` is read-only here.
- Phone and email changes are L1b-4a.2.
- When changing to a role that can't have a side, send `side: ""` in the same request. Otherwise
  the request fails with `side_not_allowed`.
- Errors use `{detail, code}`. Unknown fields, including unknown nested `person.*` fields, return
  `unknown_field`.
- Error codes:
  - 400: `invalid_role`, `invalid_side`, `side_not_allowed`, `invalid_label`, `name_required`,
    `invalid_kind`, `cannot_unset_primary`
  - 404: `lead_not_found`, `contact_link_not_found`, `contact_not_found`
  - 409: `version_conflict`, `contact_version_conflict`, `contact_already_on_lead`,
    `primary_contact_locked`
- OpenAPI: the new enums are named `ContactKindEnum` and `ContactRoleEnum` in
  `ENUM_NAME_OVERRIDES` so their names stay stable.

### Timeline events (LeadEvent)

| Kind | Data |
|---|---|
| `contact_added` | `link, contact, role, side, is_primary, new_person` |
| `contact_link_updated` | `link, contact, changes{role/side:{old,new}}, label_changed` |
| `primary_contact_changed` | `link, contact, previous_link, previous_contact` |
| `contact_removed` | `link, contact, role` |
| `contact_updated` | `link, contact, fields[]` |
| `contact_role_migrated` | `link, contact, old, new, migration` (written by the migration) |

Events never contain names, labels or contact details. They record IDs, field names and role or
side values only. Decision.

## 7. Migrations (applied to `leo_crm_test` only; not applied to `leo_crm_dev`)

### `contacts.0002_contact_version_and_naming_rule`
- Depends only on `contacts.0001`.
- Before changing anything, it checks every existing contact against the new naming rule. If any
  contact fails, it stops with "Nothing was changed" and lists up to 20 IDs (never names).
- It then adds `version` (default 1) and swaps the naming constraint.
- **Reverse:** refused while any contact has only a last name, because the old rule would reject
  those rows.

### `leads.0003_leadcontact_roles_side_label`
- Depends only on `leads.0002`.
- Before changing anything, it checks that every link's role is a current role or one of the two
  legacy roles. If not, it stops with "Nothing was changed".
- Then it:
  1. adds `side` and `label`;
  2. converts `co_owner` to `family` and `representative` to `other`, one row at a time, writing a
     `contact_role_migrated` event for each so the mapping of record IDs can be audited;
  3. adds the new constraints.
- **Reverse:** restores the legacy roles from those events. It is refused if any link has a side or
  label, or holds a role that L1a didn't have and that can't be restored. The conversion events stay
  after a reverse, because LeadEvent is append-only.
- Nothing is deleted.
- An empty `leo_crm_test` doesn't prove `leo_crm_dev` is empty. A read-only count of legacy roles
  and nameless contacts on dev should be done before any dev migration (separate approval needed).

## 8. Tests

- **SQLite:**
  - `apps/leads/tests/test_lead_contacts.py` (89 tests): roles, sides, labels, naming, primary
    rules, removal, shared person, hidden-deal protection, Read Only, cross-company, versions,
    no-ops, rollback, query counts (GET ≤7, add ≤20, primary switch ≤21, person edit ≤16).
  - Additional model and constraint tests in `apps/contacts/tests/test_models.py` and
    `apps/leads/tests/test_models.py`.
  - Full suite: 3,246 passed / 622 skipped.
- **PostgreSQL** (all passed; full suite 622 passed):
  - `apps/leads/tests/pg/test_pg_lead_contacts.py`: concurrent primary swaps, removal against a
    swap, double add, two person edits, edits through two deals, a person edit not blocked by
    `update_lead`, a person edit against link removal (both orders), database constraints.
  - `apps/leads/tests/pg/test_pg_contact_migrations.py`: conversion with event mapping,
    reverse and reapply, unexpected-role stop, reverse refusals, the contacts.0002 precheck and
    reverse refusal.
  - Updated planned-migration lists in `apps/access/tests/pg/test_pg_rollback.py`,
    `apps/access/tests/pg/test_pg_migrations.py` and
    `apps/leads/tests/pg/test_pg_leads_migrations.py`. The pinned migration count in
    `test_pg_migrations.py` went from 52 to 54. One `co_owner` fixture value was changed in
    `test_pg_leads_integrity.py`.

## 9. Open questions and limitations

- Unknown: does LEO allow company-only records for other kinds?
- Unknown: the exact list of roles that show a side. Attorney is included on the strength of the
  Manual.
- Unknown: does LEO write any activity entry on hidden deals when a shared person is edited? We
  don't.
- No phone or email CRUD, DND, phone-line rejection, contact search, or Add Another Property
  (L1b-4a.2 and later).
- `position` can't be reordered through the API yet.
- Frontend integration hasn't started; it depends on milestone F0.
