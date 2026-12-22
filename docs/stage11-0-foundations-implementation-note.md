# Stage 11.0 – Foundations and existing defect fixes (implemented, uncommitted)

Stage 11.0 fixes three defects found in the final Stage 10 review, before the Company & Team
Settings work starts. No migration. The two approved development-database operations were
completed on 2026-12-22 (see the last section).

## F1 – Default job roles

LEO companies start with seven job roles: Sales, Operations, Underwriter, TC, VA, Manager, HR
(Reverse Engineering Specification). They were defined in `JobRole.DEFAULT_ROLES` but never
created.

* `apps.accounts.services.ensure_default_job_roles(company)` is the only code that creates them.
  It only ADDS a missing role; it never renames, reactivates or deletes a role, never touches
  custom roles and never assigns a role to anybody. A default role is missing when neither its
  slug nor its name (ignoring case, as the database's unique constraint does) is used by any role
  of the company. Per role it reports `created`, `present` (the slug exists, even renamed),
  `inactive` (the slug exists but was deactivated: left deactivated) or `name_conflict` (another
  role has the name: left alone). Display name kept as `TC` (slug `tc`), as in the model.
* Locking: the company row first (`FOR NO KEY UPDATE`, the same rule as the job-role and access
  services), so callers for one company are serialised. The insert is one
  `bulk_create(..., ignore_conflicts=True)`: a writer that takes no company lock (the Django
  admin's job-role form) either committed first and its row is kept, or waits on the unique
  index and loses. A re-read reports what is actually stored. No savepoint: an error dooms the
  caller's whole transaction.
* Callers: `provision_workspace` (registration, `create_workspace`, self-service workspaces),
  inside its transaction; the Django admin when a company is ADDED (`CompanyAdmin.save_model`,
  inside the admin's transaction; editing a company does not seed); the backfill command.
* Backfill: `manage.py seed_default_job_roles` is a dry run; `--apply` writes; `--company SLUG`
  limits it to one company. Every company is included, suspended ones too. One transaction per
  company, retried on deadlock. Running it again changes nothing.
* Cost: creating a workspace takes 4 more queries (company lock, read of existing roles, one
  insert, re-read): measured 39 → 43 on SQLite and PostgreSQL; the cap in
  `test_workspace_create.test_query_count` follows.

Development database: `seed_default_job_roles --apply` was run on 2026-12-22 with approval and
created 14 job roles, 7 for each of the two companies (see the last section).

## F2 – Only an Admin grants a Team page

`team.invites`, `team.lead_distribution` and `team.default_seats` now carry `admin_grant_only`
like `team.teams`. The flag lives in the registry only (not in `access_permission`), so no
migration and no `sync_permissions` run is needed for it to apply.

* A non-Admin manager holding `team.manage_access` and the permission is refused with
  `only_admin_grants` (also inside a batch: all or nothing). Denying and clearing stay allowed.
* Admins, platform operators (Django admin) and the system actor may grant it.
* Job roles change nothing (they grant nothing). Read Only members can neither grant nor
  receive these permissions. Defaults per level are unchanged.
* Invitations rehearse as the inviter, and resend as the resender, so the same refusal applies
  there.
* Stage 8.1: a non-Admin's grant of one of them on a pending member blocks first activation
  until an Admin approves the history (`approve_pending_access` with `expected_sequence`).
* Nothing already stored is revoked: the flag checks new grants only.
* Read-only check of the development database before the change: none of the 6 invitations
  holds any permission, so none is affected; no permission overrides exist there.

Who may open the Team page is unchanged (an open LEO question).

## F3 – Switched-off accounts in Teams

An account switched off (`User.is_active` false) can keep an ACTIVE membership row. Teams now
treat it as not active:

* `list_unassigned_members` excludes it (as `accounts.services.active_members` already did);
* `create_team` and `add_member` refuse it with the existing `member_not_active` code (400);
  another company's membership still looks absent (`member_not_found`).

Unchanged on purpose: switching an account off does not remove its existing team links, it still
appears in that team's member list, and it can be taken off the team. The account is read, not
locked, when added: being switched off a moment later ends in the same state as being switched
off after joining.

## Tests

* `apps/accounts/tests/test_default_job_roles.py` – helper (partial sets, case-insensitive
  names, idempotency, isolation, unlocked writer), backfill command, Django admin add/edit and
  rollback.
* `apps/authn/tests/test_provisioning.py` – every provisioning path seeds the seven roles, held
  by nobody; a failure at any step leaves none.
* `apps/access/tests/pg/test_pg_default_job_roles.py` – real overlap on PostgreSQL: two
  seedings, unlocked writer before and after the insert, seeding versus assignment in both
  orders and versus unassignment (deadlock retry off), backfill during a provisioning, the lock
  and ON CONFLICT statements.
* `apps/access/tests/test_admin_grant_only.py`, `apps/invitations/tests/test_team_grants.py` –
  F2 for every actor kind, invitations, resend and first activation.
* `apps/teams/tests/test_services.py`, `test_api.py` – F3.
* Mutation checks: the F2 and F3 tests fail against the code before Stage 11.0; removing the
  company lock or `ignore_conflicts` from `ensure_default_job_roles` fails the PostgreSQL tests.

## Operations on the development database (completed 2026-12-22, with approval)

Both ran against `leo_crm_dev` (127.0.0.1:5433, PostgreSQL 18.6), after checking that identity,
first as read-only previews (`sync_permissions --check`, `seed_default_job_roles` dry run):

* `manage.py sync_permissions` – created the 39 `access_permission` rows (the catalog was
  empty). A second `--check` reported the catalog in sync.
* `manage.py seed_default_job_roles --apply` – created 14 job roles, the 7 defaults for each of
  the two companies. A second dry run had nothing to create.

A full-row comparison before and after showed no other change: no job role was assigned to
anybody, and no user, company, membership, invitation or audit row changed.
