# Stage 11.4 — Member Availability and Time Off (Phase 1: data layer; implemented; uncommitted)

Phase 1 adds the data layer only: models, the migration, database constraints, the audit-log
infrastructure, read services, `availability_at`, tests and this note. **It adds no API, no
write services, and nothing that writes an audit row.** Those come in Phase 2 and 3. Lead
distribution, calendar, phone routing and notifications are later stages.

## 1. Evidence and what is ours

| Item | Status |
|---|---|
| Settings → Team lists "Members (Access, Availability, Time off)" | LEO-documented (specification) |
| Profile availability: own hours, time zone, call length, seller reminders, time off | LEO-documented (manual) |
| Three time-off options: no leads and no appointments; no appointments only; no new leads only | LEO-documented (manual) |
| "Go unavailable" has no end date, and new leads skip the person | LEO-documented (manual) |
| Time off makes a rep get skipped; booking respects hours and availability | LEO-documented (specification) |
| Who may set someone's availability (self / admin / manager, not for an admin) | **Conflicting** in the LEO material; not decided here (no write path in Phase 1) |
| Go unavailable does **not** block appointments | **Our choice; unconfirmed LEO behaviour** |
| Working hours never affect new-lead eligibility | Our choice |
| Overlapping time off allowed, restrictions combine | Our choice |
| Inclusive whole local dates, note ≤ 500 characters, soft cancellation | Our choice |
| One interval per weekday, no overnight intervals | Our choice |
| Call length and seller reminders | Deferred to the calendar stage |
| Whether an absence "holds the turn" in round-robin | Unknown (LEO Chat gave contradictory answers); lead-distribution stage |

The member cards in the live LEO UI were not inspected during discovery. Nothing below claims
otherwise.

## 2. Files

New app `apps/availability/` (registered in `config/settings/base.py` after `apps.members`):

```
apps/availability/
  __init__.py  apps.py  constants.py  validators.py  models.py  services.py
  migrations/0001_initial.py
  tests/conftest.py  support.py
  tests/test_models.py  test_services.py  test_availability_at.py  test_removal_independence.py
  tests/pg/conftest.py
  tests/pg/test_pg_availability_integrity.py  test_pg_availability_migration.py  test_pg_availability_at.py
```

Pinned PostgreSQL tests updated for the new objects: `apps/access/tests/pg/test_pg_migrations.py`,
`test_pg_schema.py`, `test_pg_rollback.py`, `apps/teams/tests/pg/test_pg_teams_integrity.py`.

None of the four models is registered in Django admin (decision E).

## 3. Models

Every table has `company_id`, and the database ties each membership reference to the same
company with a composite foreign key `(company_id, x_id) → (company_id, id)`. The models' `save()`
fills `company` from the membership and refuses a cross-company reference (`cross_company`).
`bulk_create` and raw SQL skip `save()`; on PostgreSQL the composite keys still refuse them.

**MemberAvailability** (at most one per membership, created lazily by Phase 2; no row means defaults)
- `use_own_hours` (default False), `timezone` ("" = use the company's; otherwise a validated IANA
  name, and the database refuses leading or trailing spaces), `unavailable_since` (set = "Go
  unavailable", no end date), `created_at` and `updated_at`.

**MemberWorkingHours** (at most one row per membership and weekday)
- `weekday` uses Python numbering, **Monday = 0 … Sunday = 6** (decision C). `enabled`,
  `start_time` and `end_time` are also stored.
- An enabled day needs both times. If times are present, start < end, so overnight intervals are
  impossible. A disabled day may keep its saved times: turning personal hours off preserves them.

**MemberTimeOff**
- `starts_on` ≤ `ends_on` are inclusive local dates. `effect` is one of `no_leads_no_appointments`,
  `no_appointments` or `no_new_leads`. `note` is at most 500 characters and defaults to "".
- `cancelled_at` is the only cancellation marker (decision B): there is **no `status` field**, which
  also keeps the access app's architecture tripwire on `.status` assignments meaningful.
  `cancelled_at` may not precede `created_at`.
- Overlapping and even identical entries are accepted (no exclusion constraint, so `btree_gist`
  is not needed).
- Indexes: `(membership, starts_on)` and a partial `(membership, ends_on) WHERE cancelled_at IS NULL`.

**AvailabilityChangeLog** (append-only; Phase 1 writes no rows)
- `kind` is one of: `went_unavailable`, `back_available`, `hours_changed`, `timezone_changed`,
  `time_off_created`, `time_off_edited`, `time_off_cancelled`. The `time_off_*` kinds must reference
  a time-off entry and the others must not.
- Identity follows AccessChangeLog, TeamChangeLog and MembershipJobRoleChangeLog: `api` + actor;
  `django_admin` + actor; `django_admin` + operator; `system` with neither.
- `old_value` and `new_value` are JSON snapshots (decision F).
- Guards: the ORM refuses `save()` on an existing row, `delete()`, `QuerySet.update`,
  `bulk_update` and `QuerySet.delete` (`AppendOnlyViolation`). A PostgreSQL `BEFORE UPDATE OR DELETE`
  trigger refuses the same from SQL (SQLSTATE 23000, "… is append-only").
- Known limits (as for the other logs): `TRUNCATE` and a privileged owner dropping the trigger are
  not blocked.
- References are `PROTECT`: a membership or entry named by the log cannot be deleted.

## 4. Migration `availability.0001_initial`

Dependencies: `accounts.0003_companymembership_access_level_jobrole_and_more` and
`AUTH_USER_MODEL` (decision A). Depending on `accounts.0003`, not `0007`, keeps the existing
`accounts.0006` / `0007` rollback scenarios unchanged. Reversing `accounts.0003` now also reverses
`availability.0001`, between `invitations.0001` and `accounts.0007`.

Operation order:
1. 4 × CreateModel.
2. 4 × AddIndex.
3. 12 × AddConstraint.
4. 6 × RunSQL composite foreign keys: `availability_ma_company_membership_fk`,
   `availability_wh_company_membership_fk`, `availability_to_company_membership_fk`,
   `availability_log_company_target_fk`, `availability_log_company_actor_fk`,
   `availability_log_company_time_off_fk` (the last one references
   `availability_membertimeoff(company_id, id)`, backed by `availability_to_company_id_unique`).
   Each one is dropped in reverse.
5. RunSQL: function `availability_availabilitychangelog_append_only()` and trigger
   `availability_availabilitychangelog_append_only_trg` (in reverse: drop the trigger, then the
   function).
6. `RunPython(nothing, refuse_while_rows_exist)`: reversing raises `IrreversibleError` and changes
   nothing while any audit row exists. With an empty log, reversing drops the four tables and
   their data.

The migration is additive and has **not** been applied to any database.

## 5. Read services (`apps/availability/services.py`)

These are reads only: no transaction, no locks, nothing created.

- `effective_timezone(membership)` returns `(name, source)`, with source one of `member`,
  `company` or `utc_fallback`. A stored member zone that is not a valid IANA name (possible only by
  bypassing validation) falls back to the company's zone, then to UTC; the source is reported
  accurately (decision D).
- `get_settings(membership)` returns the settings with defaults and the seven weekdays (Monday
  first; a missing day is shown as disabled with no times). It uses two queries when the
  settings row exists and the membership's company is already loaded. Without a settings row,
  `effective_timezone` looks the row up again (one more query), and an unloaded company adds
  another.
- `list_time_off(membership, include_cancelled=False, start=None, end=None)` is always filtered by
  the membership's company and id. `start`/`end` keep entries overlapping that inclusive date
  range. Results are ordered by `(starts_on, created_at, id)`.

## 6. `availability_at(membership, at)`

```
accepts_new_leads    = not manually_unavailable and no active time off with
                       effect in {no_leads_no_appointments, no_new_leads}
accepts_appointments = within_hours is not False and no active time off with
                       effect in {no_leads_no_appointments, no_appointments}
within_hours         = None   if there is no availability row or use_own_hours is False
                       False  if the local weekday has no row or is disabled
                              (so all seven days disabled is always False)
                       start <= local time < end otherwise
```

- Working hours **never** affect new leads. Go unavailable **never** affects appointments; this is
  unconfirmed LEO behaviour, recorded in §1.
- `at` must be timezone-aware, otherwise `ValueError`.
- The membership is re-read: only an ACTIVE membership whose account is active is answered.
  Pending, removed, disabled-account or unknown memberships raise `AccessValidationError` with
  code `member_not_found`. A stale in-memory object is never trusted.
- Company suspension is **not** checked; callers gate on tenancy themselves.
- Go unavailable and working hours are read as they are *now*, whatever `at` is. Only time off is
  evaluated for the local date of `at`.
- At most four queries.

**Time-zone semantics.** `at` is converted to the effective zone, and time-off dates are compared
with that **local date**. The dates are never converted to fixed UTC instants. As a result:
- an entry covers local midnight to local midnight, inclusive of both end dates (in a New York
  winter, 05:00 UTC to 05:00 UTC);
- a 23-hour or 25-hour daylight-saving day is covered exactly;
- **changing the member's or the company's time zone changes which instants an existing entry
  covers.** This is intended and tested.

Working hours compare wall-clock time. Because instants are converted to local time and never
the reverse, the missing hour at spring-forward and the repeated hour at fall-back are not
ambiguous: both 01:30 readings on a fall-back day fall inside a 01:00–02:00 interval.

## 7. Permissions — Decision 4 deferred

`team.manage_availability` **keeps its existing policy unchanged**: Admin default grant, not
granted by default to User or Read Only, forced off for Read Only, grantable under the normal
grant ceiling, not `admin_grant_only`. Its registry definition, grants, the registry, grant and
member-access tests, and the Stage 11.2 note are untouched, and `sync_permissions` was not run.

The proposal to make it Admin-grant-only is **deferred**. It first needs a read-only assessment of
existing grants, overrides and pending memberships that carry it. Phase 1 uses the permission
nowhere.

When Phase 2/3 write services exist they will need their own authorisation helper, because
`access.services._authorize` hardcodes `team.manage_access`. They must also lock the company row
first, refuse a suspended company, re-check actor and target under the lock, and write one log row
per real change, with `@retry_on_deadlock`.

## 8. Member removal (Stage 11.3) — unchanged

- Removal does not touch availability rows. Settings, hours, time off (including future entries)
  and log rows survive removal unchanged.
- They are not part of the removal preview, holdings or `removal_version`, so adding or changing
  them never makes a removal plan stale. This is tested.
- After removal, `availability_at` refuses the member (`member_not_found`).
- **Future risk:** if a removed member is reactivated (Django admin only), any `unavailable_since`
  and future time off become effective again. Phase 2 or the reactivation flow should decide
  whether to surface or clear them.

## 9. Tests

SQLite (in-memory, `--nomigrations`):
- `apps/availability`: **106 passed**.
- Full suite: **2,360 passed, 498 skipped**, 0 failed. 31 of the skips are the new availability
  PostgreSQL tests below; the rest are the existing PostgreSQL-only tests.
- Mutation checks, all caught, with each file restored and its hash verified:
  - removing the cross-company check (4 tests failed);
  - treating a disabled day as enabled (2);
  - letting Go unavailable block appointments (2);
  - making the inclusive end date exclusive (13).

PostgreSQL (`leo_crm_test`, user `leo_crm_user`, 127.0.0.1:5433, PostgreSQL 18.6, OID 16689),
run with the established `--reuse-db` harness:
1. **First targeted run: 62 passed, 4 failed.** All four failures were test-only issues, corrected
   in the test files. No implementation, model or migration change was needed:
   - the raw `save_base()` cross-company rows needed explicit `created_at`/`updated_at`
     (`save_base(raw=True)` skips the automatic timestamps, so NOT NULL refused the row before
     the composite foreign key could);
   - the TRUNCATE limitation test needed `SET CONSTRAINTS ALL IMMEDIATE` inside its rollback
     boundary (pending deferred foreign-key checks block TRUNCATE in the same transaction);
   - the `robot` source case now accepts either applicable named check constraint
     (`availability_log_source_valid` or `availability_log_identity_valid`) and still requires
     SQLSTATE 23514;
   - the schema test helper `pg_type` (in `test_pg_schema.py`) now normalises Django's `time`
     to PostgreSQL's `time without time zone`.
2. **Targeted rerun: 66 passed, 0 failed.**
3. **Full PostgreSQL suite: 498 passed, 0 failed, 0 skipped.**

The harness applied `availability.0001` to `leo_crm_test` during its guarded database setup. No
database or schema was created, dropped, reset or recreated. **`leo_crm_dev` has not had
`availability.0001` applied.**

What the PostgreSQL tests cover:
- `test_pg_availability_integrity.py`:
  - the 6 composite-key structures, and refusals with SQLSTATE 23503 naming each constraint;
  - the trigger definition, UPDATE/DELETE refused with 23000, INSERT accepted, and the TRUNCATE
    limitation;
  - check (23514), unique (23505), NOT NULL (23502) and varchar (22001) refusals;
  - overlaps accepted; column types.
- `test_pg_availability_migration.py`: exact dependencies; empty-log reverse and reapply against
  a schema fingerprint, with unrelated tables and rows unchanged; refusal with a row present,
  with nothing changed.
- `test_pg_availability_at.py`: UTC session, local midnight, daylight-saving ends, zone change,
  overlaps and cancellation, hour edges, non-active members, query cap.
- Pinned-test updates:
  - migration count 46 → 47, plus an ordering assertion;
  - table count 27 → 31, with the four names listed;
  - `availability` added to the no-data check;
  - schema name sets, and `pg_type` normalising `time`;
  - the exact trigger and function lists;
  - the access and accounts.0003 rollback scenarios;
  - the Teams rollback function list.

## 10. Risks and open items

- Changing a time zone moves existing time-off coverage (intended, §6).
- TRUNCATE and privileged schema changes bypass the append-only trigger.
- The database does not restrict seconds in `TimeField`; Phase 2 validation should decide the
  granularity.
- Go unavailable and future time off persist through removal and reactivation (§8).
- Who may set another member's availability is contradictory in the LEO material; decide before
  Phase 2.
- Decision 4 (Admin-grant-only) is pending an assessment of existing data.

Phase 2 boundaries (not implemented in Phase 1):
- Editing past time-off entries is deferred to Phase 2.
- A team availability summary is not part of Phase 1 or of the currently approved scope.
- The exact seven-entry weekly-schedule input rule (seven unique weekdays, no unknown fields)
  belongs to Phase 2 write-path validation. Phase 1 has no input validator for it. The database
  already refuses duplicate weekdays, enabled days without both times, and start ≥ end, and the
  read side treats a missing day as disabled.
