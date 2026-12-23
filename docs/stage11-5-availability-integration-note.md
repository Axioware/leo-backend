# Stage 11.5 — Availability Integration and Cross-Module Readiness (11.5a implemented and validated)

Stage 11.5 prepares availability (Stage 11.4) for the modules that will consume it. Those modules
(lead distribution, phone, appointments/calendar) do not exist yet, so nothing here integrates
with them.

| Part | Scope | State |
|---|---|---|
| 11.5a | Batch read `availability_for(company, memberships, at)` | Implemented and validated; SQLite 2,850 passed / 538 skipped; PostgreSQL 538 passed, including the 14 new tests. |
| 11.5b | Company call hours and days off, in a separate business-settings app | Not started |
| 11.5c | Eligibility policy documentation | Not started (§5 is reserved for it) |

## 1. Evidence and what is ours

| Item | Status |
|---|---|
| Time off makes a rep get skipped for new leads | LEO-confirmed (specification) |
| "Go unavailable": new leads skip the person | LEO-confirmed (manual) |
| Smart Round Robin: a skipped rep "stays first in line" | LEO-confirmed (specification) |
| Company call hours: LEO will not book appointments outside them unless the member sets their own hours | LEO-confirmed (specification); Stage 11.5b |
| Go unavailable does not block appointments | Clone decision (Stage 11.4); unconfirmed LEO behaviour |
| Working hours never affect new-lead eligibility | Clone decision (Stage 11.4) |
| A batch read with the same answers as `availability_at` | Proposed clone decision (this stage) |
| Members not answered are left out of the result instead of raising (A1) | Proposed clone decision |
| No effect helpers beyond `accepts_new_leads` / `accepts_appointments` (A2) | Proposed clone decision |
| At most 1,000 distinct memberships per call (A5) | Proposed clone decision |
| Time off and Go unavailable do not hold a distribution turn; on-call presence does (D2) | **Proposed clone policy, not confirmed LEO behaviour** (LEO's answer is Unknown) |
| Everyone unavailable: the lead stays unassigned and the outcome is logged (D3) | Proposed clone policy |
| Lead assignment uses a point-in-time availability read; appointment booking guards its own races (D4) | Proposed clone policy |
| Time off added later leaves existing appointments in place; conflicts are reported (D5) | Proposed clone policy |
| Time off and Go unavailable are not applied to phone routing until LEO's behaviour is confirmed (D6) | Proposed clone policy; LEO behaviour Unknown |
| Company call hours and days off live in a separate business-settings app (D7) | Proposed clone decision |

D2–D7 are recorded here so later stages inherit them. Stage 11.5a implements none of them: it
only provides the read that they will use.

## 2. Files (11.5a)

| File | Change |
|---|---|
| `apps/availability/services.py` | `availability_for`, `MAX_BATCH`; the shared private core `_localise`, `_hours_answer`, `_compose`; `availability_at` rebuilt on that core with unchanged behaviour |
| `apps/availability/tests/test_availability_for.py` | New, 62 tests (SQLite and PostgreSQL) |
| `apps/availability/tests/pg/test_pg_availability_for.py` | New, 14 tests (`pg` marker; passed on PostgreSQL 18.6) |
| `docs/stage11-5-availability-integration-note.md` | This note |

No migration, model, API, URL, serializer, permission or settings change. No other app imports
`apps.availability`.

## 3. `availability_for(company, memberships, at)`

```python
MAX_BATCH = 1000

def availability_for(company, memberships, at) -> dict[UUID, AvailabilityAt]
```

- `company`: a `Company` or its UUID (a UUID string is accepted). Only its id is used; the
  company's time zone is read fresh with the memberships, so a stale `Company` object cannot
  change an answer.
- `memberships`: any iterable of `CompanyMembership` instances and/or UUIDs (strings accepted).
- `at`: an aware `datetime`.

Result: a plain `dict` from membership id to the existing `AvailabilityAt` dataclass. **Each
value equals `availability_at(member, at)`** at the same moment: same time zone and source, local
date and time, Go unavailable, applicable time off (same order), `within_hours`,
`accepts_new_leads` and `accepts_appointments`.

| Input | Behaviour |
|---|---|
| Duplicate ids (as instances, UUIDs or strings) | Answered once |
| Order | Keys follow each id's first occurrence |
| Pending, removed, disabled-account, unknown or unsaved membership | Left out, no error |
| Membership of another company | Left out, no error |
| Suspended company | Answered (as with `availability_at`) |
| Empty input | `{}`, no query |
| Naive `at` | `ValueError` |
| An element that is neither a membership nor a UUID; a single membership or string instead of an iterable; a company that is neither a `Company` nor a UUID | `ValueError` |
| More than 1,000 distinct ids | `ValueError`, before any query (duplicates do not count) |
| Any other non-iterable as `memberships` (for example `None`, an integer or a `Company`) | Python's `TypeError` from iterating it (not converted to `ValueError`) |

A missing key means "not an active member of this company", and a consumer treats it as not
eligible. This differs on purpose from `availability_at`, which raises `member_not_found`: a
rotation list may contain former members, and one stale entry should not fail the whole read.

### Queries

| # | Reads | Runs |
|---|---|---|
| Q1 | Memberships: requested ids, this company, `ACTIVE`, active account, with the company row | when any id is given |
| Q2 | Settings rows of the members found | when any member is active |
| Q3 | Working-hours rows of the requested members who use their own hours, restricted to the set of local weekdays needed across those members (so a member's row for another member's weekday may be read); each member then uses only its own weekday's row | when any member uses own hours |
| Q4 | Time off not cancelled, overlapping the range of the members' local dates | when any member is active |

Between Q2 and Q3 each member's zone (member's own, else company's, else UTC) and local date,
time and weekday are worked out. At one instant local dates span at most three calendar days
(UTC−12 to UTC+14), so Q4 reads at most a three-day window, then keeps per member only the
entries covering that member's own date, in `availability_at`'s order (start date, creation,
id). History and future entries outside the window are not read. Each query uses an existing
index: the membership primary key, the unique settings membership, the unique (membership,
weekday) hours row, and the partial time-off index on non-cancelled `(membership, ends_on)`.

| Members asked | Queries |
|---|---|
| none (or empty iterable) | 0 |
| none active | 1 |
| some active, none with own hours | 3 |
| some active, at least one with own hours | 4 |

These counts are measured exactly for 1, 10 and 100 members. `availability_at` is unchanged:
3 queries without own hours, 4 with.

### Shared core

`availability_at` and `availability_for` both build their answer with `_localise` (zone and local
wall clock), `_hours_answer` (`within_hours` from rows already read) and `_compose` (the
dataclass and the two `accepts_*` flags). Only how the rows are fetched differs, so the two
cannot drift apart. `availability_at` keeps its query order, its errors and its message.

### Consistency (snapshots)

`availability_for` is read-only and takes no locks. Its answer is assembled from up to four
SELECT statements. Under PostgreSQL's default **READ COMMITTED** isolation every statement
takes its own snapshot, **including inside `transaction.atomic()`**. A write committed between
two of the statements may therefore be visible to the later ones only. For example, a member's
settings may come from before a change and their time off from after it. Each value is correct
for the rows its statements saw, but the result as a whole is not guaranteed to come from one
moment.

Calling it inside `transaction.atomic()` does not change this. A future consumer that needs
every value drawn from **one** database snapshot must start a transaction at REPEATABLE READ
(or SERIALIZABLE) **before its first query**, and call `availability_for` inside it. This
function does not set the isolation level and does not lock rows.

This matches D4: lead assignment accepts a point-in-time availability read, and will
not lock availability. Appointment booking must guard against concurrent availability changes
itself, when that module exists. Nothing in 11.5a introduces availability locks.

## 4. Tests

`test_availability_for.py` (62):

- **Equivalence**: one company (New York time) with a member for each Stage 11.4 case. The
  cases are:
  - no settings row; a row with the defaults; hours saved but own hours off;
  - own hours with no rows, all days disabled, weekend missing, and Sunday hours on the DST days;
  - each time-off effect; entries spanning several days; overlapping entries; a cancelled entry;
  - Go unavailable, alone and combined with time off and hours;
  - member zones Karachi, Kiritimati (UTC+14), Etc/GMT+12 (UTC−12) and Tokyo; an invalid
    stored zone;
  - three untouched members.

  Nineteen instants are covered:
  - hour edges;
  - New York and UTC midnight;
  - an instant falling on three local dates at once;
  - weekend days;
  - both DST changes;
  - an input in another zone.

  At each instant the batch result is compared, as whole dataclasses and key order, with one
  `availability_at` call per member. The same comparison is repeated with an invalid and an
  empty company zone (the UTC fallback). A guard test checks that the cases really reach every
  outcome (each `within_hours` value, both flags both ways, member and company zone sources,
  0/1/2 spans, three local dates).
- **Who is answered**: pending, removed, disabled, unknown, unsaved and other-company members
  are left out and do not affect the others. Asking the wrong company answers nobody. Stale
  membership and company objects are re-read. A suspended company is answered. Time off never
  crosses members.
- **Input**: instances, UUIDs and strings are interchangeable; duplicates collapse to the first
  occurrence; `at` is passed through as given; empty input runs no query.
- **Refusals** (`ValueError`): a naive `at`, bad elements, a single membership or string instead
  of an iterable, a bad company, and 1,001 distinct ids (refused before any query). Other
  non-iterables raise Python's `TypeError` and are not tested. 1,000 distinct ids among 2,000
  items are accepted.
- **Cost**: exactly 3 or 4 queries for 1, 10 and 100 members; 1 query when nobody is active;
  `availability_at`'s own count is unchanged. Time off outside the date window is not fetched.

`pg/test_pg_availability_for.py` (14, passed on PostgreSQL 18.6): session time zone is UTC; equivalence at nine
instants with zones from UTC−12 to UTC+14; the three-date window; left-out members; exact query
counts for 100 members.

Regression: the existing 46 SQLite tests and 10 PostgreSQL tests of `availability_at` are
unchanged.

**Mutation checks** (SQLite, `test_availability_for.py`; source restored and its SHA-256
re-verified after each):

| Mutation | Caught by |
|---|---|
| One shared UTC date instead of each member's local date | equivalence tests |
| No company filter on memberships | wrong-company, left-out and query-count tests |
| Working-hours row not matched to the member's weekday | equivalence tests |
| Last occurrence instead of first sets the order | duplicate/order test |
| Time-off window limited to the earliest local date | equivalence tests |
| Working hours never read in the batch | equivalence, branch-guard and query-count tests |
| `MAX_BATCH` limit removed | limit test |

## 5. Eligibility policy (reserved for 11.5c)

Not written yet. Stage 11.5c will document how consumers turn `availability_for` answers into
eligibility, using D2–D6 above.

## 6. Limitations

- Go unavailable and working hours are read as they are now, whatever `at` is; only time off
  depends on `at` (unchanged from Stage 11.4).
- `within_hours` is `None` when a member has no personal schedule. Company call hours (11.5b)
  will need a separately approved change to how that case is answered.
- No snapshot guarantee across the four queries under READ COMMITTED (§3).
- A missing key does not say why a member was left out.
