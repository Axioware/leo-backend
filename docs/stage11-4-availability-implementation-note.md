# Stage 11.4 — Member Availability and Time Off (Phase 1 committed; Phase 2a–2d implemented and committed)

Stage 11.4 adds a member's availability: normal working hours, "Go unavailable" and time off.

| Part | Scope | State |
|---|---|---|
| Phase 1 | Data layer: four models, migration `availability.0001`, database constraints, audit-log infrastructure, read services, `availability_at` | Committed (`c259990`, note status `115ad46`) |
| Phase 2a | `team.manage_availability` made `admin_grant_only` (Decision 4) | Implemented, uncommitted |
| Phase 2b | Settings, working hours, time zone and "Go unavailable" endpoints; the shared write unit of work | Implemented, uncommitted |
| Phase 2c | Time-off endpoints (list, create, edit, cancel) | Implemented, uncommitted |
| Phase 2d | PostgreSQL concurrency tests, mutation checks, full PostgreSQL suite | Done, uncommitted |

Lead distribution, appointments/calendar, phone routing and notifications are later stages (§15):
nothing in Stage 11.4 consumes availability yet except `availability_at` and the API.

## 1. Evidence and what is ours

| Item | Status |
|---|---|
| Settings → Team lists "Members (Access, Availability, Time off)" | LEO-documented (specification) |
| Profile availability: own hours, time zone, call length, seller reminders, time off | LEO-documented (manual) |
| Three time-off options: no leads and no appointments; no appointments only; no new leads only | LEO-documented (manual) |
| "Go unavailable" has no end date, and new leads skip the person | LEO-documented (manual) |
| Time off makes a rep get skipped; booking respects hours and availability | LEO-documented (specification) |
| Who may set someone's availability: "the person, an admin, or a manager (not for an admin)", company-wide | LEO material, but **conflicting** across sources |
| The exact authorization matrix in §8 (including Read Only unable to change their own, and managers able to change other managers) | **Approved clone decision**, not confirmed LEO behaviour |
| `team.manage_availability` is the "manager" permission, and only an Admin grants it | Clone decision (Decision 4) |
| Go unavailable does **not** block appointments | **Clone decision; unconfirmed LEO behaviour** |
| Working hours never affect new-lead eligibility | Clone decision |
| Overlapping time off allowed, restrictions combine | Clone decision |
| Inclusive whole local dates, note ≤ 500 characters, soft cancellation | Clone decision |
| No backdating, ≤ 366 days, start ≤ 2 years ahead, ongoing entries shortened but not cancelled | Clone decisions (Phase 2c) |
| One interval per weekday, no overnight intervals, "HH:MM" without seconds | Clone decisions |
| Optimistic versions (`expected_version`) on settings and time-off edits | Clone decision |
| Call length and seller reminders | Deferred to the calendar stage |
| Whether an absence "holds the turn" in round-robin | Unknown (LEO Chat gave contradictory answers); lead-distribution stage |

The member cards in the live LEO UI were not inspected during discovery. Nothing below claims
otherwise.

## 2. Files

New app `apps/availability/` (registered in `config/settings/base.py` after `apps.members`).
Seven source modules plus the migration:

```
apps/availability/
  __init__.py  apps.py
  constants.py  validators.py  models.py  services.py          Phase 1
  write_services.py  serializers.py  views.py  urls.py          Phase 2b (serializers/views/urls extended in 2c)
  time_off.py                                                   Phase 2c
  migrations/0001_initial.py                                    Phase 1
  tests/conftest.py  support.py
  tests/test_models.py  test_services.py  test_availability_at.py  test_removal_independence.py   Phase 1
  tests/test_settings_services.py  test_settings_api.py                                           Phase 2b
  tests/test_time_off_services.py  test_time_off_api.py                                           Phase 2c
  tests/pg/conftest.py
  tests/pg/test_pg_availability_integrity.py  test_pg_availability_migration.py  test_pg_availability_at.py   Phase 1
  tests/pg/test_pg_availability_concurrency.py                                                    Phase 2d
```

Other files:
- Phase 1: pinned PostgreSQL tests updated for the new objects:
  `apps/access/tests/pg/test_pg_migrations.py`, `test_pg_schema.py`, `test_pg_rollback.py`,
  `apps/teams/tests/pg/test_pg_teams_integrity.py`.
- Phase 2a: `apps/access/registry.py`; tests in `apps/access/tests/test_registry.py`,
  `test_admin_grant_only.py`, `test_member_access_api.py`,
  `test_member_permission_override_api.py` and `apps/invitations/tests/test_team_grants.py`; a
  cross-reference in `docs/stage11-2-member-access-management-implementation-note.md`.
- Phase 2b: `config/urls.py` includes `apps.availability.urls` under the company prefix.
- Phase 2c: `config/settings/base.py`, an OpenAPI enum-name override (§13).

None of the four models is registered in Django admin (decision E). No migration was added or
changed after Phase 1.

## 3. Models

Every table has `company_id`, and the database ties each membership reference to the same
company with a composite foreign key `(company_id, x_id) → (company_id, id)`. The models' `save()`
fills `company` from the membership and refuses a cross-company reference (`cross_company`).
`bulk_create` and raw SQL skip `save()`; on PostgreSQL the composite keys still refuse them.

**MemberAvailability** (at most one per membership; no row means defaults)
- `use_own_hours` (default False), `timezone` ("" = use the company's; otherwise a validated IANA
  name, and the database refuses leading or trailing spaces), `unavailable_since` (set = "Go
  unavailable", no end date), `created_at` and `updated_at`.
- The row is created by the Phase 2b write services only when a change needs it. Reads never
  create it, and the time-off services never create it.

**MemberWorkingHours** (at most one row per membership and weekday)
- `weekday` uses Python numbering, **Monday = 0 … Sunday = 6** (decision C). `enabled`,
  `start_time` and `end_time` are also stored.
- An enabled day needs both times. If times are present, start < end, so overnight intervals are
  impossible. A disabled day may keep its saved times: turning personal hours off preserves them.
- The column can hold seconds; the write services refuse them (§10), so no migration was needed.

**MemberTimeOff**
- `starts_on` ≤ `ends_on` are inclusive local dates. `effect` is one of `no_leads_no_appointments`,
  `no_appointments` or `no_new_leads`. `note` is at most 500 characters and defaults to "".
- `cancelled_at` is the only cancellation marker (decision B): there is **no `status` field**, which
  also keeps the access app's architecture tripwire on `.status` assignments meaningful.
  `cancelled_at` may not precede `created_at`.
- Overlapping and even identical entries are accepted (no exclusion constraint, so `btree_gist`
  is not needed).
- Indexes: `(membership, starts_on)` and a partial `(membership, ends_on) WHERE cancelled_at IS NULL`.

**AvailabilityChangeLog** (append-only; written by the Phase 2b/2c services, §12)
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
   their data. Once Phase 2 writes audit rows in an environment, the migration is in practice
   irreversible there.

Database state: applied to `leo_crm_test` only (by the guarded test harness). **`availability.0001`
has NOT been applied to `leo_crm_dev`**; that needs separate approval.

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
- Cancelled entries never count.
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

## 7. Permissions — Decision 4 (Phase 2a)

Phase 1 left `team.manage_availability` unchanged. Phase 2a made it **`admin_grant_only`**: only
an Admin (or a platform operator or the system actor) may grant it.

- Unchanged: its defaults (Admin on; User and Read Only off), `admin_only` (still False),
  `read_only_safe` (still False, so it stays forced off for Read Only), and every other
  permission. A User an Admin grants it to holds it and uses it as in §8. The flag restricts who
  may *grant* the permission, not who may *hold* it.
- Effects, from the existing rules: non-Admin grants are refused (`only_admin_grants`), while
  denying or clearing stays allowed. A pending member whose grant came from a non-Admin needs an
  Admin's approval at first activation (`unauthorized_pending_grant`). An invitation from a
  non-Admin that carries the grant cannot be created, resent or accepted (`inviter_not_authorized`
  on acceptance); a Stage 11.3 takeover by the removing Admin re-judges it as that Admin.
  Grants already stored on active members stay in force.
- The flag lives in the registry only (`catalog_sync` does not store it): no migration and no
  `sync_permissions` were needed, and neither was run.
- Read-only check of `leo_crm_dev` before the change: 0 overrides, 0 audit entries, 0 pending
  invitations and 0 pending memberships for the code, so nothing there was affected. Other
  environments need their own check.
- Not changed: `team.manage_access` can still be delegated by managers who hold it. That is a
  pre-existing question outside Stage 11.4.

## 8. Authorization matrix (Phase 2b and 2c)

The same rule governs every availability write: settings PATCH, Go unavailable, and time-off
create, edit and cancel. It is decided from access levels and **effective** permissions (role
defaults plus stored overrides, through `apps.access.resolver`); job roles never grant anything.

| Actor \ target | Self | Another User or Read Only member | Another Admin |
|---|---|---|---|
| Admin | allowed | allowed | allowed |
| User with `team.manage_availability` | allowed | allowed (other managers included) | 403 `only_admin_manages_admin` |
| User without it | allowed | 403 `not_authorized` | 403 `not_authorized` |
| Read Only | 403 `read_only_cannot_modify` | 403 `read_only_cannot_modify` | 403 `read_only_cannot_modify` |
| `Actor.system()`, platform operator (`Actor.django_admin` with `access.operate_company_access`) | trusted | trusted | trusted |

- Management is company-wide, not limited to direct reports or teams.
- Reading: any active member of the company may read any active member's settings and time off,
  Read Only included.
- Tenancy (every endpoint, reads included): a non-member or former member of the company gets the
  standard company-endpoint refusal; a suspended company gets 403 `company_suspended`.
- Target: must be an ACTIVE membership of an ACTIVE account in this company, else 404
  `member_not_found`. Pending, removed, disabled-account, unknown and other-company members look
  alike.
- Actor: re-read under the lock; if no longer an active member with an active account, 403
  `actor_inactive`.
- Trusted actors skip only the matrix: suspension, the target rules and validation still apply.
  Platform-operator writes are not exposed through an API; they exist for service callers.

## 9. Unit of work: locking, transactions and versions

Every write runs in one `transaction.atomic()`, decorated with `@retry_on_deadlock`.
`write_services._open_availability_change` is shared by all five writes:

1. Target looked up without locks (a cheap `member_not_found`).
2. Company row locked `SELECT … FOR NO KEY UPDATE`, the lock every access, status, override,
   job-role, team, invitation and removal writer takes first.
3. Suspended company refused (`company_suspended`) from the locked row, for every actor.
4. Target re-read under the lock.
5. Actor re-read under the lock; its stored overrides are read only when they decide the answer.
6. Authorization (§8).

Then:
- Settings writes lock `MemberAvailability` (`FOR UPDATE`; created only when a change needs it,
  race-free under the company lock and backed by the one-row-per-member constraint), then
  `MemberWorkingHours` in weekday order (`FOR UPDATE`).
- Time-off writes lock the settings row when it exists (its time zone decides "today"), then the
  entry (`FOR UPDATE`, filtered by id, member and company, else 404 `time_off_not_found`).
- `expected_version` is compared **after** authorization, so a caller who may not write learns
  nothing about the version (as in Stage 11.3).
- Then validation of the change, the writes and the audit rows, all in the same transaction. Any
  failure, including a refused audit insert, rolls everything back.

Lock order: company → settings row → working-hours rows (weekday order) → time-off entry. Tested
on PostgreSQL by observing the waiting queries (§16).

**Who else writes what these checks read:**
- Membership status and access level (`apps.access.services`, Stage 11.3 removal), and permission
  overrides: take the company lock first. Serialized.
- Company suspension: only the Django admin (`CompanyAdmin`, plain `save()`). It takes no
  explicit lock, but its UPDATE of the company row conflicts with `FOR NO KEY UPDATE`. Serialized.
- An account's `is_active` (Django admin, account services) and a permission's `is_active`
  (catalog sync): **do not take the company lock** (accepted limitation, §17).

**Settings version** — SHA-256 over canonical JSON of: scheme `availability-settings-v1`,
membership id, `use_own_hours`, the stored time zone, and the seven days as
`[weekday, enabled, "HH:MM"|null, "HH:MM"|null]` (a missing day reads as disabled with no times).
It deliberately excludes `unavailable_since` (going unavailable never makes a settings edit stale)
and the company's time zone (a PATCH does not change it).

**Time-off version** — scheme `time-off-v1`, covering id, membership, `starts_on`, `ends_on`,
`effect`, `note` and `cancelled_at`. "Today" is not part of it; it is re-evaluated on every write.

Go unavailable has no version: it is one idempotent switch.

## 10. Settings, working hours, time zone and Go unavailable (Phase 2b)

Base path: `/api/v1/companies/{company_id}/members/{membership_id}/`. JSON bodies only (other
media types get DRF's standard 415). Errors are `{"detail", "code"}`; every response carries
`Cache-Control: no-store`.

**`GET availability/`** — any active member. Response:

```json
{
  "membership_id": "…",
  "use_own_hours": true,
  "timezone": "America/New_York",
  "effective_timezone": "America/New_York",
  "timezone_source": "member",
  "unavailable": false,
  "unavailable_since": null,
  "working_hours": [
    {"weekday": 0, "enabled": true, "start_time": "09:00", "end_time": "17:00"},
    "… always seven days, Monday (0) first …"
  ],
  "version": "<64 lowercase hex>"
}
```

`timezone` "" means the company's zone; `timezone_source` is `member`, `company` or `utc_fallback`.

**`PATCH availability/`** — §8 matrix. Body: `expected_version` (required) plus any of
`use_own_hours` (bool), `timezone` (IANA name, or "" for the company's), `working_hours` (exactly
seven days, one per weekday, each `{weekday, enabled, start_time, end_time}`). Returns the
settings as GET. Only `expected_version`, or values equal to the current ones, is a 200 that
writes nothing.
- Times are "HH:MM", 24-hour. Seconds are refused (`seconds_not_allowed`).
- Each day needs all four keys. Send both times or neither (`times_required`); an enabled day
  needs both; start must be before end (`start_not_before_end`). A disabled day may carry times
  (stored as sent) or nulls.
- 400 codes: `invalid_request`, `unknown_field`, `working_hours_incomplete`, `duplicate_weekday`,
  `invalid_weekday`, `invalid_working_hours`, `times_required`, `start_not_before_end`,
  `invalid_time`, `seconds_not_allowed`, `invalid_timezone`.
- 409 `stale_version`.

**`PUT availability/unavailable/`** — §8 matrix. Body `{"unavailable": true|false}`. Idempotent:
asking for the current state is a 200 that writes nothing. `true` sets `unavailable_since` to now;
`false` clears it. It stops new leads only (`availability_at`); appointments are not affected
(clone decision, §1). Returns the settings as GET.

Query caps (SQLite tests): GET ≤ 6, a first full-week PATCH ≤ 21, PUT ≤ 15.

## 11. Time off (Phase 2c)

**`GET time-off/`** — any active member. Paginated (page size 25), ordered by
`(starts_on, created_at, id)`. Query parameters: `include_cancelled` (`true`/`false`, default
false), `from` and `to` (`YYYY-MM-DD`; keep entries overlapping the inclusive range). A malformed
date is 400 `invalid_date`, `from` after `to` is 400 `invalid_range`, a bad flag 400
`invalid_request`. Each entry:

```json
{
  "id": "…", "starts_on": "2030-07-01", "ends_on": "2030-07-05",
  "effect": "no_new_leads", "note": "", "cancelled_at": null,
  "state": "upcoming", "version": "<64 lowercase hex>",
  "created_at": "…", "updated_at": "…"
}
```

**`POST time-off/`** — §8 matrix. Body `starts_on`, `ends_on`, `effect` (required) and `note`
(optional). 201 with the entry.

**`PATCH time-off/{time_off_id}/`** — §8 matrix. Body `expected_version` (required) plus any of
`starts_on`, `ends_on`, `effect`, `note`. 200 with the entry.

**`POST time-off/{time_off_id}/cancel/`** — §8 matrix. Body `{"expected_version": …}`. 200 with the
entry (kept, `cancelled_at` set from the real clock).

**State and lifecycle.** "Today" is the member's local date now, in the effective time zone
(member's, else the company's, else UTC), read under the lock.

| State | Condition | Edit | Cancel |
|---|---|---|---|
| upcoming | `starts_on` > today | any field, under the creation rules | yes |
| ongoing | `starts_on` ≤ today ≤ `ends_on` | `ends_on` and `note` only | **no** (409 `time_off_not_editable`; shorten instead) |
| past | `ends_on` < today | no (409 `time_off_not_editable`) | no (409 `time_off_not_editable`) |
| cancelled | `cancelled_at` set | no (409 `time_off_cancelled`) | no (409 `time_off_cancelled`) |

**Date rules** (creation, and an upcoming entry's edit): `starts_on` ≥ today (`backdated`) and
≤ today + 2 years (`too_far_ahead`; 29 February maps to 28 February); `ends_on` ≥ `starts_on`
(`dates_out_of_order`); at most 366 days with both ends included (`too_long`). An ongoing entry's
new `ends_on` must be ≥ yesterday (`backdated`; yesterday ends it now and makes it past),
≥ `starts_on` and within 366 days. Sending an unchanged value for a field an ongoing entry may not
change is accepted; a different one is 409 `time_off_not_editable`.

Other: `note` ≤ 500 characters (`note_too_long`), `effect` one of the three (`invalid_effect`),
strict `YYYY-MM-DD` dates (`invalid_date`). Overlaps are allowed. There is no approval step and no
idempotency key. An entry of another member or company is 404 `time_off_not_found`.

A time-zone change can move an entry between states, because "today" follows the zone.

Query caps (SQLite tests): list ≤ 7, create/edit/cancel ≤ 14.

**API limitations retained from Phase 2c:**
- An out-of-range or malformed `page` gets DRF's standard 404 body (`{"detail": "Invalid page."}`),
  without the `code` field used elsewhere.
- Unknown GET query parameters are ignored, not refused. (Unknown body fields are refused with
  `unknown_field`.)

## 12. Audit

One `AvailabilityChangeLog` row per kind of real change, in the write's transaction; a request
that changes nothing writes nothing. API writes record source `api` and the acting membership.

| Kind | Written by | `old_value` → `new_value` |
|---|---|---|
| `hours_changed` | settings PATCH changing `use_own_hours` and/or days | `use_own_hours` if changed; `days`: the changed weekdays only, before and after |
| `timezone_changed` | settings PATCH changing the stored zone | `{"timezone": old}` → `{"timezone": new}` |
| `went_unavailable` / `back_available` | Go unavailable PUT | `{"unavailable_since": …}` |
| `time_off_created` | POST | `null` → the entry's dates, effect and note |
| `time_off_edited` | PATCH | the changed fields only, before and after |
| `time_off_cancelled` | cancel | `{"cancelled_at": null}` → `{"cancelled_at": …}` |

One PATCH can write both `hours_changed` and `timezone_changed`. The `time_off_*` rows reference the
entry.

## 13. OpenAPI enum-name override (`config/settings/base.py`)

Phase 2c's time-off serializers have a choice field named `effect`, as do the Stage 11.2
permission-override serializers (`grant`/`deny`). drf-spectacular derives enum names from field
names, so the two collided: `spectacular --validate --fail-on-warn` failed with an enum-naming
warning. Naming only the time-off enum was not enough: the existing enum was renamed to
`Effect628Enum`, a change to the published Stage 11.2 schema. `SPECTACULAR_SETTINGS` now names
both:

```python
"ENUM_NAME_OVERRIDES": {
    "EffectEnum": ["grant", "deny"],
    "TimeOffEffectEnum": "apps.availability.constants.TIME_OFF_EFFECTS",
},
```

The permission-override enum keeps its name `EffectEnum`; time off's is `TimeOffEffectEnum`. This
affects the generated schema only, not runtime behaviour.

## 14. Member removal and reactivation (Stage 11.3)

- Removal does not touch availability rows. Settings, hours, time off (including future entries)
  and log rows survive removal unchanged.
- They are not part of the removal preview, holdings or `removal_version`, so adding or changing
  them never makes a removal plan stale. This is tested.
- After removal, the member is `member_not_found` for `availability_at` and for every availability
  endpoint.
- Phase 2d tested removal racing an availability write in both orders (no deadlock; a write that
  waited on a removal sees the member gone).
- **Reactivation** (Django admin only): nothing clears the rows, so a reactivated member's
  `unavailable_since` and future time off become effective again. No code surfaces this and no
  test covers reactivation specifically. Open item (§17).

## 15. Deferred integrations

Not implemented in Stage 11.4, and nothing here claims they exist:
- **Lead distribution**: will read `accepts_new_leads`. Whether an absent rep "holds the turn" is
  unknown (§1).
- **Appointments / calendar**: will read `accepts_appointments` and working hours. Call length and
  seller reminders belong there.
- **Phone routing**: no availability behaviour defined yet.
- **Notifications**: no availability or time-off notifications are sent.
- A team availability summary is not part of the approved scope.

## 16. Tests

Test counts per file (`apps/availability`):

| File | Tests | Phase |
|---|---|---|
| `test_models.py` | 46 | 1 |
| `test_services.py` | 12 | 1 |
| `test_availability_at.py` | 46 | 1 |
| `test_removal_independence.py` | 2 | 1 |
| `test_settings_services.py` | 132 | 2b |
| `test_settings_api.py` | 98 | 2b |
| `test_time_off_services.py` | 95 | 2c |
| `test_time_off_api.py` | 73 | 2c |
| **SQLite total** | **504** | |
| `pg/test_pg_availability_integrity.py` | 18 | 1 |
| `pg/test_pg_availability_migration.py` | 3 | 1 |
| `pg/test_pg_availability_at.py` | 10 | 1 |
| `pg/test_pg_availability_concurrency.py` | 26 | 2d |
| **PostgreSQL total** | **57** | |

### Phase 1

SQLite (in-memory, `--nomigrations`):
- `apps/availability`: **106 passed**.
- Full suite: **2,360 passed, 498 skipped**, 0 failed.
- Mutation checks, all caught, with each file restored and its hash verified: removing the
  cross-company check (4 tests failed); treating a disabled day as enabled (2); letting Go
  unavailable block appointments (2); making the inclusive end date exclusive (13).

PostgreSQL (`leo_crm_test`, user `leo_crm_user`, 127.0.0.1:5433, PostgreSQL 18.6, OID 16689),
with the established `--reuse-db` harness:
1. **First targeted run: 62 passed, 4 failed.** All four were test-only issues, corrected in the
   test files; no implementation, model or migration change was needed:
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

What the Phase 1 PostgreSQL tests cover:
- `test_pg_availability_integrity.py`: the 6 composite-key structures and refusals with SQLSTATE
  23503 naming each constraint; the trigger definition, UPDATE/DELETE refused with 23000, INSERT
  accepted, and the TRUNCATE limitation; check (23514), unique (23505), NOT NULL (23502) and
  varchar (22001) refusals; overlaps accepted; column types.
- `test_pg_availability_migration.py`: exact dependencies; empty-log reverse and reapply against
  a schema fingerprint, with unrelated tables and rows unchanged; refusal with a row present,
  with nothing changed.
- `test_pg_availability_at.py`: UTC session, local midnight, daylight-saving ends, zone change,
  overlaps and cancellation, hour edges, non-active members, query cap.
- Pinned-test updates: migration count 46 → 47 plus an ordering assertion; table count 27 → 31;
  `availability` in the no-data check; schema name sets; the exact trigger and function lists; the
  access and accounts.0003 rollback scenarios; the Teams rollback function list.

### Phase 2a (in-memory SQLite)

`test_admin_grant_only.py` 63 passed; `test_team_grants.py` 24 passed; `test_member_access_api.py`
39 passed; `test_member_permission_override_api.py` 61 passed. Full suite: **2,390 passed, 498
skipped**, 0 failed.

### Phase 2b and 2c (in-memory SQLite)

- After Phase 2b: full suite **2,620 passed, 498 skipped**, 0 failed.
- After Phase 2c: full suite **2,788 passed, 498 skipped**, 0 failed; `apps/availability` 504
  passed, 31 skipped (the Phase 1 PostgreSQL tests).
- Coverage: the full §8 matrix per operation, tenancy and target rules, every validation code,
  version checks after authorization, no-op requests writing nothing, audit rows per kind,
  rollback when an audit insert fails, time-zone-dependent "today", the state table, pagination
  and filters, and the query caps in §10–§11.
- The full SQLite suite was not rerun after Phase 2d, which added only the PostgreSQL-marked
  concurrency file (26 tests, skipped on SQLite) and changed no source.

### Phase 2d (PostgreSQL concurrency, mutations, full suite)

Target verified before every run and inside the test process: `leo_crm_test`, 127.0.0.1:5433,
PostgreSQL 18.6, OID 16689, not in recovery, 47/47 migrations. `--reuse-db`; nothing created,
dropped or reset; deadlock retries disabled (`MAX_ATTEMPTS=1`) so a deadlock would fail the test.

`test_pg_availability_concurrency.py` (26 tests; real worker connections, synchronised by
observing `pg_blocking_pids`, not by sleeping):
- PATCH racing a demotion (both orders), the loss of `team.manage_availability`, the target's
  removal, and a company suspension committed through `save()`;
- two PATCHes with the same version (one wins, the other 409 `stale_version`);
- time-off edit racing cancellation (both orders);
- Go unavailable twice at once (one audit row) and unavailable-then-back in order;
- concurrent first writes creating the settings row once;
- no deadlock with access management, member removal (both orders, plus removing the member being
  changed) and invitation acceptance (both orders);
- an audit insert refused by PostgreSQL rolls back each of the five operations;
- the observed lock order (settings and entry rows after the company); a write on another company
  does not wait; the access services still lock the company first.
- The tests check final state, results, audit counts and the absence of partial writes; those
  using worker connections also check that no worker connection or open transaction is left.

Results:
- First 10-repetition attempt: run 1 had **24 passed, 2 failed** (test_4 and test_6[edit]) on the
  leaked-connection check: a closed connection leaves `pg_stat_activity` a moment later. Reported
  and stopped. With approval, only the test helper `settled()` was changed to poll (20 s deadline,
  10 ms interval, as `Harness.close()` does). No source change.
- Then **10 sequential runs: 26 passed each**, 0 leftover connections, no deadlocks or timeouts.
- **Mutation checks: 11 of 11 caught** for the intended reason, each source file restored and its
  SHA-256 verified: self-only rule removed; Admin-target protection removed; Read Only allowed to
  write; suspension re-check removed (also caught by PostgreSQL test_4); settings and time-off
  versions compared before authorization (2); past entries editable; ongoing entries cancellable;
  no audit row for Go unavailable; no audit row for time-off creation; a failing audit insert
  swallowed (also caught by PostgreSQL test_12).
- **Full PostgreSQL suite: 524 passed, 0 failed, 0 skipped, 0 errors** (498 + 26).
- Static checks: `manage.py check`, `makemigrations --check --dry-run`,
  `spectacular --validate --fail-on-warn`, `pip check` and `git diff --check` all clean.

## 17. Accepted limitations, risks and open items

- **Account deactivation does not take the company lock.** An actor or target whose account is
  disabled at the same moment as an availability change may see that change commit. The same
  accepted limitation as Stages 11.1–11.3; not tested as a race.
- Catalog sync changes a permission's `is_active` without the company lock. A retired code's
  override stops counting; `team.manage_availability` is in the registry, so a sync of this code
  base does not retire it.
- Changing a time zone moves existing time-off coverage and can change an entry's state (§6, §11).
- TRUNCATE and privileged schema changes bypass the append-only trigger.
- Go unavailable and future time off persist through removal and reactivation (§14); whether
  reactivation should surface or clear them is undecided.
- Who may set another member's availability is contradictory in the LEO material; §8 is the
  approved clone decision and should be revisited if LEO's behaviour is confirmed differently.
- Whether an absent rep "holds the turn" in round-robin is unknown (lead-distribution stage).
- Invalid `page` responses lack a `code`, and unknown GET parameters are ignored (§11).
- `availability.0001` is not applied to `leo_crm_dev`; Phase 2 cannot be exercised there until it
  is (separate approval). Applying it is additive, and reversal becomes impossible once audit rows
  exist.
