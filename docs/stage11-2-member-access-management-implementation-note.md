# Stage 11.2 – Member Access Management API (implemented; committed)

Stage 11.2 adds an API for the **Settings → Team** access matrix. With it, an authorised member can:

* read the permission catalog,
* read another member's access card,
* change that member's access level,
* set or clear one permission override at a time.

There is no new table and no migration. Every write goes through the existing Stage 7 / 8.1
access services (`change_access_level`, `set_permission_override`, `clear_permission_override`).
Their authorisation, locking and audit rules are reused, not reimplemented.

Step status:

| Step | Scope | Status |
|---|---|---|
| 1 | Catalog and access-card reads | Implemented, approved |
| 2 | Access-level change | Implemented, approved |
| 3 | Permission override set and clear | Implemented, approved |
| 4 | This note and OpenAPI check | Implemented, approved |
| 5 | PostgreSQL concurrency tests, full PostgreSQL suite | Complete |

## Approved decisions

* **D1:** stored overrides are shown, but only on the access-card endpoint and only to callers
  allowed to read it: Admins and members whose effective permissions include
  `team.manage_access`. No other endpoint exposes raw overrides; `/me/` and the members list show
  effective values only.
* **D2:** one permission override per request, with individual PUT and DELETE per code. There is
  no full-matrix replacement.
* **D3:** the pending-access review and approval API (`approve_pending_access`) is **out of
  scope**.
* Any active member of the company may read the catalog.
* Access-card readers may read their own card. Nobody may change their own access.
* An unknown permission code returns **400 `unknown_permission`**.
* DELETE is idempotent: clearing a code that has no stored override returns 204 and writes
  nothing. DELETE can clear a stored override of a **retired** permission.

## Common rules (all five endpoints)

* All five live under `/api/v1/companies/{company_id}/` and require a valid JWT access token.
  Without one the response is 401.
* The caller must be an **active member** of an **active or trial** company, resolved by the
  existing `resolve_tenant`:

  | Caller | Response |
  |---|---|
  | Not a member, or another company's member | 404 |
  | Former, pending or disabled member | 404 |
  | Company suspended | 403 |

* Every response sets **`Cache-Control: no-store`**, success and error alike. `NoStoreMixin`
  covers the error responses as well.
* Errors use the standard body `{"detail": "<message>", "code": "<code>"}`.
* Target lookups are scoped to the URL's company. A target must be an **active** membership of an
  **active** user account (`accounts.services.active_member`). Otherwise the response is
  404 `member_not_found`. That covers pending, removed, disabled, unknown and other-company
  targets alike, so the endpoint does not reveal which case applies.

## 1. GET `permissions/catalog/`

Allowed for any active member. The response is the permission registry itself, in registry order
(grouped by `module`). It is code, not company data: identical for every company and every member,
with no stored values.

```json
[
  {
    "code": "leads.scope",
    "module": "leads",
    "action": "scope",
    "name": "Lead visibility",
    "kind": "choice",
    "choices": ["own", "all"],
    "defaults": {"admin": "all", "user": "own", "read_only": "all"},
    "admin_only": false,
    "admin_grant_only": false,
    "read_only_safe": true
  },
  {
    "code": "ai.bot",
    "module": "ai",
    "action": "manage",
    "name": "AI: Bot",
    "kind": "boolean",
    "choices": [],
    "defaults": {"admin": true, "user": false, "read_only": false},
    "admin_only": false,
    "admin_grant_only": false,
    "read_only_safe": false
  }
]
```

Fields:

* `choices`: lowest first; used by choice permissions only.
* `defaults`: the value of each access level before any override.
* `admin_only`: the permission can never be granted to a non-Admin.
* `admin_grant_only`: only an Admin may grant it (currently `team.invites`, `team.teams`, `team.lead_distribution` and
  `team.default_seats`, see Stage 11.0; and, since Stage 11.4 Decision 4, `team.manage_availability`). It restricts
  who may grant the permission, not who may hold it.
* `read_only_safe`: the permission may be granted to a Read Only member.

The internal fields `description` and `provisional` are **not** exposed. The response is not
paginated (39 entries).

## 2. GET `members/{membership_id}/access/`

Allowed for Admins and members holding `team.manage_access`. The caller's permissions are
resolved for this request.

Check order:

1. Authorisation. Others get 403 `not_authorized` **before** the target is looked up, so
   unauthorised callers cannot probe membership IDs.
2. Target lookup. A target that is not listed gets 404 `member_not_found`.

```json
{
  "id": "<membership uuid>",
  "access_level": "user",
  "permissions": {"leads.scope": "all", "leads.view": true, "ai.bot": false, "...": "..."},
  "overrides": [
    {"code": "leads.scope", "effect": "grant", "value": "all", "retired": false}
  ]
}
```

* `permissions`: the member's **effective** values, exactly what the server enforces (the
  resolver's `resolve_values`). Its keys are the codes of the permission registry (in code).
  After a permission sync (`manage.py sync_permissions`), these are exactly the active codes of
  the catalog table.
* `overrides`: the **stored** rows behind them (D1), ordered by code.
  * `value`: the granted choice, or empty.
  * `retired: true`: the permission has been retired from the catalog. The row is kept but has no
    effect.
  * An Admin's own stored rows are listed but ignored by the resolver (Admins have everything).

## 3. PUT `members/{membership_id}/access-level/`

Request: `{"access_level": "admin" | "user" | "read_only"}`.
Response: 200 with the access card (section 2) as it is after the change.

Request validation runs before any database access:

| Body | Response |
|---|---|
| Not a JSON object | 400 `invalid_request` |
| A key other than `access_level` | 400 `unknown_field` |
| `access_level` missing or not text | 400 `invalid_request` |
| Not one of the three levels | 400 `invalid_access_level` |

The view then calls `services.change_member_access_level`:

1. Inside one transaction, pre-check the target (404 `member_not_found`).
2. Lock the company row (`SELECT … FOR NO KEY UPDATE`, company first as in Stage 7.3/7.4).
3. Re-check the target under that lock.
4. Call the existing `change_access_level`, which locks the target and the actor and authorises
   **under the lock**.

Retried on deadlock (`retry_on_deadlock`).

Restrictions, all enforced by the existing service:

* **Self-edit:** nobody changes their own level → 403 `cannot_edit_self` (Admins included).
* **Authority:** only an Admin or a holder of `team.manage_access` → 403 `not_authorized`.
* **Admin targets:** only an Admin changes another Admin → 403 `only_admin_manages_admin`.
* **Making an Admin:** only an Admin may promote → 403 `only_admin_creates_admin`.
* **Grant ceiling:** a non-Admin manager cannot raise any effective value beyond their own
  → 403 `exceeds_grant_ceiling`.
  * This matters for User → Read Only: Read Only raises `leads.scope` from `own` to `all`, so a
    User-level manager needs `leads.scope = all` to make that change. This is existing Stage 7
    behaviour, tested.
* **Last Admin:** demoting the last active Admin → 400 `last_admin`. It is unreachable through
  this API, because an Admin cannot edit themselves and only an Admin can edit an Admin, so a
  second Admin always exists. The mapping is tested by forcing the service check.
* **Actor:** an actor whose own membership stopped being active → 403 `actor_inactive`.

## 4. PUT `members/{membership_id}/permissions/{code}/`

Request: `{"effect": "grant" | "deny", "value": "<choice or empty>"}`. `value` is optional
(default `""`, at most 50 characters). It is required for a grant of a choice permission and must
be empty otherwise.

Response: 200 with the access card after the change.

Request validation:

| Body | Response |
|---|---|
| Not a JSON object | 400 `invalid_request` |
| A key other than `effect` / `value` | 400 `unknown_field` |
| `effect` or `value` not text | 400 `invalid_request` |
| `effect` not grant/deny, or `value` too long | 400 `invalid_override_value` |

The view then calls `services.set_member_permission_override`: the same company-first
pre-check / lock / re-check wrapper, then the existing `set_permission_override`. That service
authorises under the company lock and **again after locking the permission row**
(`FOR SHARE` on PostgreSQL), so a concurrent catalog change or access change cannot slip between
the check and the write.

Restrictions, all from the existing service:

| Rule | Code |
|---|---|
| Self-edit | 403 `cannot_edit_self` |
| Authority (Admin or `team.manage_access`) | 403 `not_authorized` |
| Admin targets: only an Admin manages an Admin, and Admins take no overrides | 403 `only_admin_manages_admin`; 400 `admin_overrides_not_allowed` |
| Unknown code | 400 `unknown_permission` |
| Code known to the registry but not synced to the catalog table | 400 `permission_not_in_catalog` |
| Retired permission | 400 `permission_retired` |
| Invalid effect/value combination (e.g. a value on a boolean, a choice not offered, no value on a choice grant) | 400 `invalid_override_value` |
| Admin-only permission (`admin_only`) granted to a non-Admin | 400 `permission_admin_only` |
| Grant to a Read Only member of a permission that is not `read_only_safe` | 400 `read_only_clamp` |
| Admin-grant-only permission (`admin_grant_only`) granted by a non-Admin manager | 403 `only_admin_grants` |
| Grant ceiling: a manager cannot grant beyond what they hold | 403 `exceeds_grant_ceiling` |

## 5. DELETE `members/{membership_id}/permissions/{code}/`

No body. Response: **204** with no content.

* The code must exist in the catalog table. Otherwise → 400 `unknown_permission`.
* **Retired** codes are accepted, so a stale stored row can always be removed.
* The view calls `services.clear_member_permission_override` (same wrapper), then the existing
  `clear_permission_override`, with the same self, authority and Admin-target rules as PUT.
* An Admin may clear rows left on another Admin (they are inert).

## Audit behaviour (AccessChangeLog)

Every real change writes **one** append-only `AccessChangeLog` entry in the same transaction,
with the Stage 8.1 per-target sequence number. The actor is the calling membership
(`Actor.api`).

| Operation | Kind | old → new |
|---|---|---|
| Level change | `access_level` | `user` → `read_only` (etc.) |
| Grant | `grant` | previous stored value (`""` if none) → `grant`, or `grant:<choice>` e.g. `grant:all` |
| Deny | `deny` | previous → `deny` |
| Clear | `cleared` | previous (e.g. `deny`) → `""` |

**No-ops write nothing.** These succeed and create no audit entry:

* setting the level already held,
* setting exactly the override already stored,
* clearing a code with no stored row.

Tests assert both the absence of an entry and zero write queries.

## Immediate effect

There is no cache. Permissions are resolved from the database on every request (memoised only
within one request). After a successful change:

* the returned card already shows the new state;
* the target's next request (`/me/`, members list, any permission check) uses it.

Both are covered by tests.

## Retired permissions

* They stay in the catalog table with `is_active = false` and are not in the registry's active
  set. The catalog endpoint lists registry definitions only.
* Retired rows appear on the card with `retired: true`, with no effect on `permissions`.
* PUT is refused (400 `permission_retired`). DELETE is allowed and audited as `cleared`.

## Query counts (measured on SQLite; enforced as test caps)

| Request | Queries |
|---|---|
| Catalog GET | 2 |
| Card GET, Admin caller | 4 |
| Card GET, manager caller | 5 (one extra to resolve the caller's own `team.manage_access`) |
| Access-level change | 18 |
| Access-level no-op | 15 (zero writes) |
| Override PUT | 22 |
| Override DELETE | 21 |
| Override no-op | 16 (zero writes) |

The counts do not grow with the number of overrides or catalog entries: the card reads all
overrides in one query (`resolver.get_effective_with_overrides`).

The caps also hold on PostgreSQL. The API tests that enforce them ran unchanged as part of the
full PostgreSQL suite (Step 5) and passed. No separate per-request PostgreSQL counts were
recorded.

## Tests and checks

New test files:

| File | Tests | Step | Runs on |
|---|---|---|---|
| `apps/access/tests/test_member_access_api.py` | 39 | 1 | SQLite and PostgreSQL |
| `apps/access/tests/test_member_access_level_api.py` | 49 | 2 | SQLite and PostgreSQL |
| `apps/access/tests/test_member_permission_override_api.py` | 60 | 3 | SQLite and PostgreSQL |
| `apps/access/tests/pg/test_pg_member_access_api.py` | 12 | 5 | PostgreSQL only (marked `pg`) |

The three API test files cover:

* Admin, User and Read Only callers; managers with and without `team.manage_access`; the Manager
  job role alone (grants nothing);
* self-edit; pending, removed, disabled and cross-company targets; suspended company; former
  members;
* every body validation case and HTTP method restrictions;
* set, update, clear and repeated no-ops, with exact audit entries;
* subsequent-request visibility;
* no-store headers;
* query caps.

The PostgreSQL file races the three API wrappers (`change_member_access_level`,
`set_member_permission_override`, `clear_member_permission_override`). Each scenario runs once
per wrapper. A competing transaction holds the company row lock with its change uncommitted
while the wrapper waits. The scenarios:

| Scenario (the competing change) | Expected outcome for the waiting wrapper |
|---|---|
| The target is removed (`set_membership_status`) | 400 `member_not_found` from the wrapper's re-check under the lock; the service is never entered |
| The target's account is disabled | 400 `member_not_found`, likewise |
| The acting member is removed | 403 `actor_inactive` from the service (the wrapper checks only the target) |
| Another member is removed (control) | The change is made, with exactly one audit entry |

The waits are synchronised with gates and confirmed by PostgreSQL itself, not by sleeps:

* `pg_blocking_pids` shows the wrapper blocked by the holder;
* `pg_stat_activity` shows it waiting on `accounts_company … FOR NO KEY UPDATE`;
* a per-worker hook shows the access service not yet entered, so the wrapper is waiting on its
  own lock.

Every refused case asserts that the target's level, its stored overrides and its audit entries
are unchanged. Each test then runs the shared audit-replay invariant check.

Results after Step 3 (SQLite and static checks):

| Check | Result |
|---|---|
| Steps 1–3 tests | 148 passed |
| Full SQLite suite | 2092 passed, 429 skipped (PostgreSQL-only), 0 failed |
| `manage.py check` | No issues |
| `makemigrations --check --dry-run` | No changes detected |
| `pip check` | No broken requirements |
| `spectacular --validate --fail-on-warn` | Exit 0, no warnings (re-run for this note) |

The full SQLite run above predates the PostgreSQL-only file. On SQLite that file's 12 tests are
skipped. The SQLite suite was not rerun after it was added.

Results of Step 5 (PostgreSQL `leo_crm_test`, 127.0.0.1:5433, PostgreSQL 18.6; existing database
reused with `--reuse-db`, none created or dropped):

| Check | Result |
|---|---|
| New API-wrapper race tests (`test_pg_member_access_api.py`) | 12 passed |
| Existing concurrency modules (`test_pg_conc_admins`, `test_pg_conc_overrides`, `test_pg_level_change_vs_sync`, `test_pg_conc_catalog`, `test_pg_conc_locking`, `test_pg_conc_integrity`, `test_pg_retry`) | 89 passed |
| Complete concurrency set (the above together), repeated | 10 of 10 runs passed, 101 passed each run, 0 failed |
| Full PostgreSQL suite | 2533 passed, 0 failed, 0 skipped |
| `manage.py check` | No issues |
| `makemigrations --check --dry-run` | No changes detected |
| `pip check` | No broken requirements |
| `spectacular --validate --fail-on-warn` | Exit 0, no warnings; schema unchanged from Step 4 |

Mutation checks (SQLite):

| Mutation | Result |
|---|---|
| Removing the card's `manage_access` check | Caught |
| Removing company scoping | Caught |
| Removing the active-account filter | Caught |
| Removing the target filter of each write | Caught |
| Removing DELETE's catalog check | Caught |
| Removing only the re-check under the company lock | **Survived on SQLite**, where no real concurrent transaction is possible. |

The re-check under the company lock is now exercised and verified by the PostgreSQL race tests
(Step 5). Those tests assert the refusal code that only that re-check produces
(`member_not_found`), with the access service not entered. No deliberate mutation of the
implementation was run on PostgreSQL to show that the tests catch its removal.

## Files

Modified:

* `apps/access/resolver.py`: `get_effective_with_overrides`.
* `apps/access/serializers.py`: catalog, card, override and request serializers.
* `apps/access/services.py`: `change_member_access_level`, `set_member_permission_override`,
  `clear_member_permission_override` (thin, company-first wrappers).
* `apps/access/views.py`: four views.
* `apps/access/urls.py`: four routes.
* `apps/accounts/services.py`: `active_member`.

New: the four test files above (three API test files and
`apps/access/tests/pg/test_pg_member_access_api.py`) and this note. No migration and no change to the permission
catalog or its defaults.

## Unresolved questions and limitations

* **Q-M: Manager job-role default rights.** LEO's documentation says managers can set access for
  others. The backend models this as the permission `team.manage_access` (provisional, marked
  `[P]` in the registry), **not** as a power of the "Manager" job role. Whether LEO grants rights
  automatically to holders of the Manager role is unconfirmed. Job roles grant nothing here.
* **Q1: Who may open the Team page.** It is not documented whether ordinary Users and Read Only
  members can open Settings → Team in LEO. The API allows any active member to read the catalog
  and members list; access cards and changes need `team.manage_access`.
* **Concurrency coverage is split between two layers.**
  * The races that matter to the underlying services are covered by the existing Stage 7/8.1
    PostgreSQL tests: two changes on one target, actor demotion or removal, catalog retirement
    vs grant, the last Admin, lock order and deadlock retry.
  * The wrappers' own target checks are covered by the 12 new race tests.
  * No new test races a level change against an override write through the API wrappers; that
    pairing is covered at the service level only.
* **No production Redis or SMTP testing is included.** These endpoints send no email and use no
  cache. Throttling of these endpoints is not configured (the global defaults apply) and is left
  for the production-hardening stage.
* Pending-access approval (D3), member removal and handover (Stage 11.3), and full-matrix PUT
  (D2) are out of scope. Member removal is documented in
  `stage11-3-member-removal-implementation-note.md`. These Stage 11.2 endpoints still answer 404
  for a target whose account is disabled, while removal accepts such a target.
* OpenAPI: the schema describes all five operations correctly (request bodies, 200/204 bodies,
  documented 400/403/404 `Error` bodies). Two minor gaps were left unchanged, to avoid editing
  implementation files in a documentation step:
  * the path parameters (`code`, `membership_id`) have no description;
  * the framework-level 401/403/404 of the catalog GET is not listed, which matches the existing
    endpoints' convention.
