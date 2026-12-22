# Stage 11.1 – Job role API and member role assignment (implemented, uncommitted)

Stage 11.1 lets a company list its job roles and lets an authorised member give a job role to,
or take one from, another member, one role per call. It adds one table, an append-only audit
log, in the additive migration `accounts.0007_membershipjobrolechangelog`, which was applied to
the development database on 2026-12-22 with approval (see "Migration" below).

Job roles are labels. **They never grant a permission or change effective permissions.** A
member holding the "Manager" role has exactly the permissions of their access level and
overrides (covered by tests). Creating, renaming and deactivating roles is out of scope; they
stay in the Django admin.

## Endpoints

All three live under `/api/v1/companies/{company_id}/`. Each needs an active member of an active
company, the usual tenant rules apply (other company or former member gives 404, suspended
company gives 403), and every response is `Cache-Control: no-store`.

| Method | Path | Result |
|---|---|---|
| GET | `job-roles/` | Paged list of `{id, name, slug, is_active}`, ordered by name. Active roles only. |
| GET | `job-roles/?include_inactive=true` | Inactive roles too. Admins and holders of `team.manage_access` only (others get 403 `not_authorized`). A value other than `true`/`false` gives 400 `invalid_request`. |
| POST | `members/{membership_id}/job-roles/` | Body `{"job_role_id": "<uuid>"}`. Returns 201 when given, 200 when the member already held it (nothing written). Response `{id, job_roles}` lists the member's active roles. |
| DELETE | `members/{membership_id}/job-roles/{job_role_id}/` | Returns 204. |

Errors use the standard `{detail, code}` body:
* 400 `unknown_field`, `invalid_request`, `job_role_inactive`.
* 403 `not_authorized`, `cannot_edit_self`, `only_admin_manages_admin`, `actor_inactive`.
* 404 `member_not_found` (also pending, removed or disabled targets), `job_role_not_found` (also
  another company's role), `job_role_not_assigned`.

There is no full-set PUT (decision D4).

## Authorisation (reused, not duplicated)

`apps.access.services.open_member_change(actor, target)` is a thin wrapper over the access
services' own `_open`, `_read_overrides`, `_authorize(needs_admin=False)` and `_identity`. A job-role
change is therefore authorised by exactly the code that authorises an access change:

* Only an Admin or a member holding `team.manage_access` (re-read under the company lock) may
  change another member's roles. Read Only members cannot hold it effectively.
* Only an Admin may change an Admin's roles.
* **Nobody changes their own roles, Admins included** (`cannot_edit_self`, decision D1).
* Django-admin operators and the system actor are trusted, as in the access services.

**Sole Admin restriction.** A company with one Admin cannot give that Admin a job role through
the API: nobody else is allowed to. Workaround: a platform operator edits the membership in the
Django admin ("Company memberships", job-role inline). That path is not audited (see below).

## Locking

The lock order is company row (`FOR NO KEY UPDATE`), then target membership, then acting
membership (all from `_open`), then the job-role row (`FOR UPDATE`). It matches every existing
company-locked service (access, Teams, invitations, provisioning), so all of them serialise
without deadlock (PostgreSQL tests below). The role-row lock serialises against a Django-admin
deactivation, which takes no company lock: a deactivation committed first refuses the
assignment (`job_role_inactive`). A deactivation that has to wait keeps the existing assignment.
The target is checked twice: before any lock (so an unknown id is answered alike for everybody)
and again under the company lock (a removal may have committed meanwhile). Both services retry
on deadlock. The insert sits in a savepoint with the unique constraint as backstop.

Inactive roles: a new assignment is refused (in the service, and in `MembershipJobRole.save()`).
Removal still works, and a role the member already holds answers 200 with no change.

## Audit: `MembershipJobRoleChangeLog`

This is a separate table, not part of `AccessChangeLog`, whose kinds Stage 8.1 replays (decision
D2). It follows the `TeamChangeLog` pattern:
* Columns: `company`, `target`, `job_role`, `kind` (`assigned`/`unassigned`), `actor`
  (membership), `operator` (user), `source` (`api`/`django_admin`/`system`), `created_at`.
* CHECK constraints on kind, source and identity (API rows need an actor, Django-admin rows an
  operator).
* Composite foreign keys tie target, actor and job role to the row's company.
* The ORM refuses update and delete. A PostgreSQL trigger refuses `UPDATE` and `DELETE` from raw
  SQL.
* Read-only in the Django admin.

One row is written per real change, in the same transaction. A no-op 200 writes nothing.

**Coverage is limited.** The log records assignments and removals made through the Stage 11.1
services, which means the API. Two existing paths call the older `assign_job_role` /
`unassign_job_role` and are **not yet recorded**: the Django-admin membership inline, and
invitation acceptance (roles chosen on the invitation). Bringing them in is a later step.

## Migration `accounts.0007_membershipjobrolechangelog`

* Depends on `accounts.0006_company_created_by`. Purely additive: one new table, two indexes,
  three composite foreign keys, one trigger function and trigger. No existing table is touched.
* Reversible **only while the log is empty**. The last operation refuses to reverse when rows
  exist (`IrreversibleError`, nothing changed), so a rollback cannot silently destroy audit
  history (same rule as `access.0003`). To roll back with rows present, back up the table first
  and decide explicitly. The migration never deletes them itself.
* Development database (`leo_crm_dev`, 127.0.0.1:5433, PostgreSQL 18.6): **applied on
  2026-12-22**, with approval. `django_migrations` records it at 2026-12-22 00:48:32 UTC.
  * Backup taken first with the PostgreSQL 18 `pg_dump` and verified with `pg_restore --list`:
    `/home/axioware/leo-db-backups/leo_crm_dev-pre-stage11-1-20261222-004534.dump`
    (SHA-256 `b929a9252822698c0cb86edb33ab00f44a237873e56c43f192345308df0431f2`).
  * Command: `DJANGO_SETTINGS_MODULE=config.settings.dev .venv/bin/python manage.py migrate accounts 0007`.
  * Verified afterwards:
    * 46 migrations applied, none pending;
    * the table, its constraints, the three company-scoped foreign keys and the trigger are
      present;
    * the audit table held zero rows;
    * all other data was unchanged.

## Tests

* `apps/accounts/tests/test_member_job_roles.py`: the services, covering who may and who may
  not, self, Admin targets, target and role states, idempotency, no permission change, and the
  log's guards and identity.
* `apps/access/tests/test_job_role_api.py`: the endpoints, covering shapes, status codes,
  `include_inactive`, isolation (including a swapped company id), bad bodies, a flat query
  count, the schema and 405s.
* `apps/access/tests/pg/test_pg_member_job_roles.py`: real PostgreSQL overlap (each race waits
  until `pg_blocking_pids` shows the second call blocked), covering two assignments, assignment
  against removal, double removal, promotion against a manager's change (both orders), losing
  `team.manage_access`, removal from the company (both orders), Django-admin deactivation (both
  orders), Teams and invitation acceptance (both orders, no deadlock), the lock statement order,
  the append-only trigger and the composite foreign keys.
* Updated inventories: `test_pg_schema.py` (foreign keys, trigger), `test_pg_migrations.py`
  (46 migrations, 27 tables) and `test_pg_rollback.py` (0007 in reverse plans, plus a new
  empty-log rollback/reapply test and a refused-rollback test), and
  `apps/teams/tests/pg/test_pg_teams_integrity.py` (the job-role log's trigger function remains
  after a Teams rollback).
