# Stage 8.1: pending-member permission escalation, and its hardening

Three commits: `Fix pending membership permission escalation` (the fix), `Harden pending
membership activation authorization` (the follow-up that corrects the first review) and a third
that corrects the four defects of the final review (approval precondition, migration
reversibility, codes the registry lacks, recorded starting level). This document describes the
final state.

## Root cause (verified by tests that failed before the fix)

The grant ceiling compares the target's permission values before and after a change. Both
callers resolved the target as inactive unless its status was `active`, and an inactive member
resolves to nothing. For a pending member "before" and "after" were therefore both all-off and
the ceiling never applied. A non-Admin access manager could, beyond their own authority, store
grants, clear denies and raise the access level of a pending member. It all took effect when an
Admin activated the member.

## Invariant

A non-Admin never stores on a pending membership anything that would give it more than they
hold. A membership is not activated for the first time while **any** permission increase still
contributing to its access lacks someone who is currently entitled to have made it.

## Write time

A pending member is judged by what it **would** hold once active, so the rules are those for
active members: registry and resolver semantics, choice rank, Read Only clamp, Admin-only and
Admin-grant-only restrictions.

* Retired permissions count as in force on both sides of the comparison, for active and pending
  members alike (their overrides come back with the permission). A non-Admin therefore cannot
  clear a deny on a retired permission for free, and a catalog sync cannot change the verdict of
  a write that is in progress. A code that is not in the registry at all cannot be judged, so
  only an Admin may clear a deny on it.
* The actor must have an ACTIVE membership **and** an active user account (`actor_inactive`
  otherwise).
* Lowering a grant (for example `leads.delete` or a choice value to a lower one) stays allowed
  and still records the reducer in the audit entry, but it no longer replaces `granted_by`. The
  original grantor keeps vouching for what is left.
* Admin-level pending memberships: stored grants are judged and checked like any other, so an
  unauthorized grant cannot hide behind the Admin level and wake up on demotion. Only Admins can
  grant the Admin level.

## First activation: how the increases are found

"First activation" means `joined_at` is empty (so it covers pending -> removed -> active).
`set_membership_status` runs `_assert_pending_access_authorized` for every actor, including the
Django admin and the system. Former members keep their access without a new check.

`granted_by` is no longer what decides; the audit log is. The member's `AccessChangeLog` is
replayed from the default state (level User, no overrides) in order:

1. Each entry carries `sequence`, a per-membership order number assigned in the same INSERT as
   the entry (migration `access.0002`). `created_at` alone cannot order entries reliably.
   Where it starts: if the member has a `created` entry (see "The starting level"), that entry
   must be the first one and gives the initial level; otherwise the start is inferred from the
   first access-level entry (or the current level) and must be User or Read Only.
2. Two views are kept: the member's access level, and the stored overrides as they would resolve
   at User level, so an override hidden by Read Only or Admin level is still tracked.
3. For every permission a chain of contributors is kept, one per rank step. A raise appends a
   contributor for each new step; a lowering truncates the steps above it and adds none. So a
   grant by A, raised by B and lowered by C leaves A (and B only if the remaining step is B's).
4. Grants, access-level increases and cleared denies are all increases. Each contributor must
   still be able to vouch for the step now.
5. If the member was approved by an Admin (below), replay starts at the last approval.

A contributor vouches only when, at activation time:

| Contributor | Vouches when |
|---|---|
| system | always |
| platform operator without a membership | operator's user account is active |
| platform operator with a membership | account is active |
| API actor who is an active Admin | membership ACTIVE and account active |
| API actor, not Admin | membership ACTIVE, account active, holds `team.manage_access`, holds at least the step's value (judged as in "Retired permissions" below), and the permission is not Admin-grant-only |
| anyone, for an approval or an Admin-level step | only an Admin |

Their membership, account and overrides are read in one statement (`_contributor_facts`), so
the verdict is one consistent snapshot.

Only what is still stored needs someone to answer for it. A permission that was granted and
then cleared, denied or lowered leaves nobody responsible for the part that is gone, including a
code the registry no longer has: for such a code (which cannot be ranked) the contributor who
last stored the grant that is still there answers for it, and only an Admin or a trusted actor
can. A clear or a deny of it, by anyone, leaves nothing to answer for.

Failure is closed. These are refused with `unverifiable_pending_access`: entries with no
sequence (legacy or directly written rows) and no later approval, an entry whose old value does
not match the replayed state, a final replayed state that differs from the stored level or
overrides, a creation record that is not the first entry or is duplicated, a start at an
unexplained level. A member with no history, or whose increases are
all vouched for, activates normally. A refusal changes nothing: status, overrides and audit log
stay as they were.

### How an Admin resolves a blocked activation

* `unauthorized_pending_grant`: the message lists the codes. The Admin either approves the access
  as it stands (below), or changes it: lower, clear or re-grant through the existing services.
  Re-doing a change makes the Admin the contributor.
* `unverifiable_pending_access`: the same options. Approval is the way out for legacy rows.

`approve_pending_access(actor, target, expected_sequence)` (Admin or trusted actor, not for
oneself, only while `joined_at` is empty) writes one `approved` audit entry for the level and one
per stored override, then returns.

**The approval is of the history that was reviewed.** The Admin gets the history **and** its
version from `review_pending_access(company_id, target)`, which returns both from one query
(`PendingAccessReview.version` and `.entries`, oldest first, legacy unordered rows first). The
version is the highest `sequence` among the very rows returned, so the two are the same snapshot
and no change can fall between them. It takes no lock, is scoped to the company (a member of
another company is `target_not_found`), and passes the version back as `expected_sequence`.
`pending_access_version(target)` still exists and returns the same number as a bare, separately
read value; do not pair it with a separately read history, because two reads can straddle a
change. Inside the approval, under the company
lock, it is compared with the latest entry; if anything was logged meanwhile (a grant, a level
change, another approval, a status change) the call fails with `stale_approval`, writes nothing,
and the Admin reviews again. No change can be approved unseen. Writers all take the same company
lock, so the comparison and the approval are one atomic step; the version is not itself a lock. Those entries make the Admin answer for everything before them. An
Admin who later leaves or is deactivated stops vouching, and the activation is blocked again
until someone approves again. The Django admin has no screen for this; it goes through the
service.

## The starting level

A membership can start at any level (invitations may create an Admin), and the log must say so,
or an Admin-level start has no explanation. `record_membership_created(actor, target)` writes a
`created` entry (old `""`, new the level) as the member's first and only entry, for a pending
member that never activated. The actor must be an Admin or trusted, so a manager cannot make one.
Every creation path calls it right after inserting the row (the Django admin add form does, as
the operator when they hold the operator permission, otherwise as the system; Invitations must
too). Replay then starts from that level: User and Read Only need nobody's authority, an Admin
start is the creator's act and counts only while they are still an active Admin. Because the
start is recorded, an unlogged change of level afterwards no longer looks like the start and is
caught as unverifiable.

A membership without a record (older ones, or a creator that did not call it) is still handled
by inference: a User or Read Only start works, an Admin start needs an approval. Activation
checks are never bypassed for Admin-created memberships; only the baseline is made explicit.

## Engineering decisions (not LEO behaviour; change if wanted)

* "First activation" is `joined_at` empty; former members are not re-checked.
* Operator trust requires only an active account.
* Legacy rows are unverifiable and need an Admin's approval rather than being trusted.
* A grant that gives nothing at activation does not block; if a later level change wakes it,
  that change is authorized then.
* Account deactivation (`User.is_active`) disables a vouching contributor and an acting actor.
* Retired permissions. For the member being activated, a retired permission's stored overrides
  count as in force (they return with the permission). For a contributor's own authority the rule
  is the same as the write-time ceiling: what they hold is the lower of "retired overrides ignored"
  and "retired overrides in force". So a manager whose authority over a code came only from a grant
  of that code **cannot vouch while that permission remains retired**, and the activation stays
  blocked (`unauthorized_pending_grant`) until the permission returns to the registry (a sync that
  reactivates it) or an Admin approves the access. Authority that comes from the manager's level,
  or from a permission that is not retired, is unaffected. This is conservative on purpose; the
  refusal is temporary and never changes anything stored.

## Schema and rolling it back

* `access.0002_changelog_sequence_and_approval`: nullable `sequence` column, unique
  `(target, sequence)`, the `approved` kind in the two check constraints. Existing rows keep NULL
  sequence, which is why they are unverifiable.
* `access.0003_approval_rollback_guard`: no schema change. Its reverse step refuses while any
  `approved` row exists.
* `access.0004_changelog_created_kind`: the `created` kind in the two check constraints. Its
  reverse step refuses while any `created` row exists.

**Run `manage.py migrate` on the development database yourself; it was not run from here.**

The audit log is append-only (ORM guard and PostgreSQL trigger), so `approved` and `created`
rows can never be deleted or edited, and the older constraints reject them. Rolling back is
therefore possible only while no such row exists, and is refused with a message otherwise:

| Rollback | Possible when | What happens |
|---|---|---|
| 0004 -> 0003 | no `created` row exists (approvals do not matter) | drops the `created` kind only; the log, sequence numbers included, is untouched |
| 0003 -> 0002 (or lower) | no `approved` row exists | nothing changes by itself; it only guards |
| 0002 -> 0001 | no approval and no `created` row; **also** needs 0004 and 0003 undone first, which `migrate access 0001_initial` does in order | drops `sequence` and the constraint. The order numbers are lost for good: after re-applying, every row has NULL sequence and is unverifiable until approved |

If a rollback is refused, nothing in the log changed. Each migration is its own transaction, so a
refusal at 0003 still leaves a successful undo of 0004 in place (the next `migrate access` redoes
it). **Recovery:** stay on the newer schema (`manage.py migrate access` to return to the latest);
the old schema cannot hold these rows. If a rollback is unavoidable, restore a database backup
taken before the approvals or creation records were written; do not delete log rows, the trigger
exists to stop exactly that. (A database where only 0002 was applied, without 0003, and holding
approvals, would fail the rollback at the constraint instead, inside its transaction and with
nothing lost. Apply the three migrations together.) Tested before and after such rows exist
(`test_pg_rollback.py`).

## Concurrency

No new locks and no change in lock order (company row, then target, then actor; override rows,
then permission rows by code). `sequence` is computed inside the INSERT under the company lock,
so it is gapless per member and needs no extra query. Everything that can change a contributor's
standing (grants, level changes, deny clears, status changes) holds the company lock, so
activation sees it wholly or not at all. A catalog sync and an account deactivation do not take
that lock, but `_contributor_facts` reads in a single statement: the change either committed
before the statement (activation refuses) or it did not (activation proceeds, as if it ran
first). An uncommitted change neither blocks nor counts. Deadlock retry covers activation and
`approve_pending_access`; refusals are not retried. `review_pending_access` is one lock-free read: it adds no lock and changes no lock order.

## Tests

* `apps/access/tests/test_pending_grants.py`, `test_pending_retry.py`: policy, every first-review
  finding, Django admin activation, approval, retry (simulated deadlocks).
* `apps/access/tests/test_pending_followup.py`: the approval precondition (`stale_approval`), the
  review snapshot (one statement, ordering, legacy rows, company scope), codes the registry lacks,
  and the recorded starting level (`record_membership_created`).
* `apps/access/tests/pg/test_pg_pending_grants.py`: races on separate connections. Overlap is
  forced by holding the first call before its first audit write (or around
  `_contributor_facts`) and waiting until PostgreSQL reports the second call blocked on it, or
  until the other commit has finished; nothing relies on timing. Includes approval against
  changes, activation, demotion and level changes in both orders, gapless sequence numbers under
  six queued writers, the database constraints, catalog retirement and reactivation, and the
  review snapshot: a reader takes snapshots while writers commit and every one must be exactly
  entries 1..version.
* `apps/access/tests/pg/test_pg_rollback.py`: rollback of `access.0004`, `0003` and `0002` with
  and without `approved` / `created` rows (refusals change nothing).
* `apps/access/tests/pg/test_pg_retry.py`: real deadlocks against `approve_pending_access` and the
  first-activation check, retried with one set of audit rows.

## Historical cleanup (review offline; nothing here was run against any database)

The fix cannot repair data written earlier. Review, preferably with the change log:

* Overrides whose log entry has source `api` and whose actor is not an Admin and did not hold
  the granted value or `team.manage_access` at the time (unauthorized grants).
* Access-level raises by non-Admins on pending members, and cleared denies by non-Admins
  (including on retired permissions), which previously were never checked.
* Pending memberships that have any history: they will need approval or re-doing.
* Rows with NULL `sequence` (all rows before `access.0002`) on members who are still pending.
* Pending memberships without a `created` entry that were created at the Admin level: these
  need an approval.
* Active members whose `joined_at` is NULL: removing and re-activating them counts as a first
  activation.
* Active members already escalated stay escalated; remove the grant or level through the services.
* Grants whose `granted_by` was replaced by a reducer before this fix: provenance is lost; the
  change log still has the original grantor.

## Not covered

* The Django admin cannot edit overrides or approve; there is no access-management API yet.

## Notes for Stage 9 (invitations)

* **Creation:** insert the membership pending, then call `record_membership_created(actor, target)`
  in the same transaction. The actor must be an Admin (or trusted); it records the starting
  access level, including an Admin start, and is refused once the member has any history. Without
  it, a User or Read Only start still works by inference and an Admin start needs an approval.
  Nothing enforces the call: add a test that every creation site makes it.
* **Activation:** go through `set_membership_status`. Expect `unauthorized_pending_grant` and
  `unverifiable_pending_access` when an invitation is accepted, and show them to an Admin.
* **Resolving a block:** an Admin calls `review_pending_access(company_id, target)`, reads
  the entries, and passes `version` as `expected_sequence` to
  `approve_pending_access(actor, target, expected_sequence)`. If anything was logged for the member
  since (a grant, a level or status change, another approval) the call fails with `stale_approval`,
  writes nothing, and the Admin must review again. Do not read the version and the history
  separately.
