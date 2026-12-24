# Stage L1b-2 — Lead seats: assign, replace and clear (implemented, uncommitted)

Status: implemented and tested; not committed; no migration; nothing applied to `leo_crm_dev`.
PostgreSQL tests ran on `leo_crm_test` only. Builds on L1a (`1f867bb`) and L1b-1 (`40bea4d`).

Evidence labels: **Spec** (LEO specification documents in `docs/`), **Spec [L]** (recorded there as
observed live), **Inferred**, **Decision** (approved implementation decision, not verified LEO
behaviour), **Unknown**. No live LEO research was possible.

## 1. Files

| File | Change |
|---|---|
| `apps/leads/seats.py` | Seat policy: `ASSIGN` / `CLEAR` contexts, `_may_change` (the one rule), `reauthorize`, holder `FOR SHARE` lock |
| `apps/leads/editing.py` | `assign_seat`, `clear_seat`, `_seat_locked` (ordering); `_lock_visible` shared with L1b-1 |
| `apps/leads/constants.py` | Event kind `seat_cleared` |
| `apps/leads/serializers.py`, `views.py`, `urls.py` | `SeatAssignSerializer`, `LeadSeatView`, route `leads/{id}/seats/{role}/` |
| Tests | `tests/test_seats.py` (26), `tests/pg/test_pg_leads_seats.py` (7) |

## 2. What LEO says (evidence)

| Topic | Evidence | Clone |
|---|---|---|
| Seats on a lead | Spec: "Sales, Operation, TC, Underwriter, Manager (bulk assign also lists VA)"; the lead record shows "five team seats" | The five roles, unchanged |
| Claim / reassign | Spec: "Unclaimed seats can be claimed. Reassigning asks who keeps each report credit" | Replace is supported; claim and the credit choice are not (see 7) |
| Who assigns | Spec: bulk "assign seat … (admins and managers for some)"; Automations "API Assign permission"; distribution assigns the Sales seat | **Decision**: Admins only (provisional) |
| Manager seat | Teams report [UI tooltip]: a member's "reports to" manager "is auto-added to the lead's Managers seat when the person takes a sales or dispo seat" | One holder per role kept; no automatic add (the clone has no "reports to" field) |
| Default seats | Spec [L]: Default underwriter / Operation rep / TC only preselect a person in the move wizard; the seat is written when the move is saved | Not part of L1b-2 (gate forms) |

## 3. Endpoints (under `/api/v1/companies/{company_id}/leads/{lead_id}/`)

| Method and path | Body | Success |
|---|---|---|
| `PUT seats/{role}/` | `{"expected_version": N, "membership": "<uuid>"}` | 200, lead detail (assign or replace) |
| `DELETE seats/{role}/?expected_version=N` | none | 200, lead detail (clear) |

`role` is one of `sales`, `operations`, `tc`, `underwriter`, `manager`. Errors (`{"detail", "code"}`,
`no-store`, as in L1b-1):

- 400 `invalid_seat_role`, `invalid_request`, `unknown_field`, `seat_holder_not_found` (unknown,
  another company's, pending, removed or disabled-account member), `seat_holder_read_only`.
- 403 `not_authorized` (not an Admin; also an Admin demoted, removed or deactivated meanwhile),
  suspended company.
- 404 `lead_not_found` (unknown, out of scope, deleted, another company's).
- 409 `version_conflict` with `current_version`, **only for actors the policy allows**.

## 4. Authorization (Decision, provisional)

- Only Admins may assign, replace or clear any seat. The rule is `seats._may_change(access_level)`;
  changing it changes the policy for both endpoints, without touching the services or the data model
  (tested by swapping it).
- The view lets any active member through (`MEMBER_ONLY`); the service decides, in this order:
  1. resolve the lead through `scope.get_visible_lead` (404 if not visible);
  2. `seats.authorize` (403 if refused; a refused actor never reaches the version comparison, so it
     cannot learn the current version);
  3. lock the lead row (`FOR NO KEY UPDATE OF` the lead, no joins), re-resolving it through `scope`;
  4. `seats.reauthorize`: company row `FOR SHARE`, then the actor's membership is re-read (active,
     active account, still Admin);
  5. compare `expected_version` (409);
  6. validate the holder and lock its membership row `FOR SHARE`;
  7. write the seat, bump the version and write the event, all in the same transaction.
- Holder rules (Inferred, unchanged from L1a): active membership of the same company, active account,
  not Read Only.
- `pipeline_*.view` and `leads.edit` play no part in seat changes. No new permission code.

## 5. Lock order and concurrency

Seat change: **lead → company (`FOR SHARE`) → holder membership (`FOR SHARE`)**. Access changes and
member removal take the company row first (`FOR NO KEY UPDATE`), then membership rows, and lock no
lead, so the order is global and no lock cycle is possible. No `LeadCounter` lock is taken.

Consequences (all tested on PostgreSQL):
- Two changes to the same lead serialize on the lead row; at the same version one wins and the other
  gets `version_conflict`. The same holds for a seat change against an ordinary edit (both orders).
- A member removal started while an assignment holds its locks waits on the company row until the
  assignment commits. (Approved: removal does not clear the seat; it was valid when assigned.)
- An assignment that reaches the company row while a removal holds it waits, then finds the holder
  removed: `seat_holder_not_found`, nothing written.
- The holder's membership row is held `FOR SHARE`: a `FOR UPDATE` on it waits.
- Shared locks do not block one another, so seat changes on different leads run in parallel.

`FOR SHARE` is issued as SQL on PostgreSQL only (Django's ORM has no shared row lock); SQLite has no
row locks and skips it.

## 6. Versions and events

| Change | Writes |
|---|---|
| Assign (empty seat) | seat row; `seat_assigned` `{role, membership, previous: null}` |
| Replace | seat row updated (`assigned_at` = now); `seat_assigned` `{role, membership, previous}` |
| Clear | seat row deleted; `seat_cleared` `{role, previous}` |
| Same holder / clearing an empty seat | nothing (no event, same version) |

A real change increments `version` and writes exactly one append-only event in the same transaction;
a failed event write rolls back the seat change and the version (tested for assign, replace, clear).
Seat history lives in these events (the seat table holds the current holder only). They appear in
the L1b-1 activity timeline. `Lead.created_by` is never touched; the creator keeps seeing the lead
after its seats are cleared (L1a creator rule). Archived leads accept seat changes (Decision);
deleted leads are 404.

## 7. Unresolved and not implemented

- **Who may assign** in LEO (Admins only is provisional): bulk "admins and managers for some",
  automations' "API Assign permission", claim by reps.
- **Manager multiplicity**: the Teams report says "Managers seat" and auto-adds a reporting manager;
  the clone keeps one holder per role (database unique constraint), and has no "reports to" field.
  Several managers would need a migration and a different constraint.
- **VA**: listed for bulk assign and phone ring-first, absent from the "five team seats" of the lead
  record. Not added (would need a constants entry and a migration widening the role check).
- **Report credit**: LEO asks who keeps each report credit on reassignment. Not modelled; the
  `previous` holder is recorded so credit can be reconstructed when reporting exists.
- **Member removal**: removal neither lists nor clears lead seats (Stage 11.3 predates leads). A
  removed member keeps seats already held; only new assignments refuse inactive holders.
- Claiming unclaimed leads, distribution, default-seat preselection and hand-off forms: later stages.

## 8. Tests

- SQLite (`test_seats.py`, 26): Admin assigns each role; replace and clear with `previous`; no-ops;
  one holder per role and one person in several seats; User and Read Only refused with no version
  leak; invisible leads 404 before the policy; stale version 409 for an Admin; invalid roles and
  bodies; holder rules (Read Only, other company, unknown, pending, removed, disabled account);
  `created_by` unchanged; visibility follows seats and the creator rule; archived allowed, deleted
  404; suspended company; timeline integration; rollback for assign, replace and clear; an actor
  demoted between the checks is refused under the lock; the policy is one function; creation-time
  seat rules unchanged.
- PostgreSQL (`test_pg_leads_seats.py`, 7): the races in section 5, plus "no counter lock".

## 9. Results

- SQLite, full suite (in-memory): 3,040 passed, 581 skipped, 0 failed.
- PostgreSQL on `leo_crm_test` (127.0.0.1:5433, 18.6, OID 16689, 52 migrations; read-only identity
  preflight before and after; no migration applied): the new file passed 10 of 10 sequential runs
  (after a test-only fix to the holder-row probe, which first ran outside a transaction). The full
  PostgreSQL suite passed 581, 0 failed, no warnings.
- Static checks clean: `check`, `makemigrations --check`, `spectacular --fail-on-warn`, `pip check`,
  `git diff --check`.
