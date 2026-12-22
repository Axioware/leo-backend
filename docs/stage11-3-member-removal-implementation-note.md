# Stage 11.3 – Member Removal and Access Handover (implemented; committed)

Stage 11.3 lets an Admin remove a member from a company in two calls:

* a **preview**: what the member holds, the handover choices and a `version` of that state;
* a **confirmation**: removal as previewed, with the member's pending invitations either revoked
  or taken over by the removing Admin.

Everything happens in one transaction. There is no new table and no migration: the new
`apps/members` app combines existing services (`set_membership_status`, `unlink_membership`,
`revoke_invitation`, `resend_invitation`) and reimplements none of their rules.

Phase status:

| Phase | Scope | Status |
|---|---|---|
| 1 | Holdings, removal version, GET preview | Implemented, approved |
| 2 | POST removal with invitation revocation; hardening N2–N4 | Implemented, approved |
| 3 | Invitation takeover | Implemented, approved |
| 4 | PostgreSQL concurrency tests, full PostgreSQL suite, PostgreSQL mutation checks | Complete |
| 5 | This note and two docstring corrections | Implemented |

## 1. What LEO documents and what we chose

**Documented LEO behaviour** (from `Leo_CRM_Reverse_Engineering_Specification.docx` and the Stage 8
Teams report):

* Remove on a member card is a guided handover of **deals, phone line and reports**, and access
  ends at the last step.
* That removal is a different action from × on a team card, which drops one team link.
* A team whose last person leaves still exists and shows 0 people.
* Reassigning a seat asks who keeps each report credit.

**Not documented:** what each step of the removal flow shows or does.

**Supplied by the project brief, not by the specifications:** the four step names "What they
hold", "Move the work", "Their line" and "Confirm". The specifications neither confirm nor list
them.

**Our implementation choices:** everything else in this note, in particular:

* the **invitation handover** (revoke or take over), which is our own addition and not described
  LEO behaviour;
* the preview / version / confirmation mechanism;
* the error codes and the decisions below.

## 2. Approved decisions

* **D1:** deals, phone lines and report credit are not tracked by the backend yet. The preview
  shows them as `null`, and nothing hands them over.
* **D2:** only an Admin removes a member; nobody removes themselves; the company keeps at least
  one active Admin.
* **D3:** the pending invitations the member sent are either `revoke`d or taken over
  (`take_over`) by the removing Admin.
* **D4:** job roles and stored permission overrides are kept on the removed membership.
* **D5:** reactivation is through the Django admin only. There is no API for it.
* **D6:** only ACTIVE memberships can be removed. A membership whose user account is disabled can
  still be removed. Pending memberships get 404.
* **D7:** no removal reason is recorded.
* **D8:** no invitation history table.

Refinements:

* **O1:** the version is compared after authorisation, so an unauthorised caller learns that
  first, not that the plan is stale.
* **O2:** `sent_invitations` stays in the request.
* **O3:** Django-admin removal is unchanged (section 14).
* **O4:** `teams_left` lists team ids only.
* **O5:** an invitation that expires between the preview and the confirmation gives 409.
* **O6:** invitations that had already expired are left untouched.
* **H1/H4:** a suspended company is refused immediately after the company lock, for every actor,
  `Actor.system()` included.
* **H2:** that refusal is 403 `{"detail": "This company is suspended.", "code":
  "company_suspended"}`.
* **H3:** a body that is not JSON gets DRF's standard 415.
* **T1:** the result has separate `invitations_revoked` and `invitations_taken_over` lists.
* **T2:** no copy link is returned.
* **T3:** a takeover restarts the 48 hours.
* **T4:** an invitation the Admin cannot re-issue fails the whole removal.
* **T7:** the takeover audit gap is documented (section 16).

## 3. Common rules (both methods)

* Route: `/api/v1/companies/{company_id}/members/{membership_id}/removal/`. A valid JWT access
  token is required; without one the response is 401.
* The usual tenant check (`resolve_tenant`) runs first:

  | Caller | Response |
  |---|---|
  | Not a member, or another company's member | 404 |
  | Former, pending or disabled member | 404 |
  | Company already suspended when the request arrives | 403 `{"detail": "This company is suspended."}` (DRF body, no `code`) |

* Then **Admins only**: anyone else gets 403 `{"detail": "Only Admins can remove members.",
  "code": "not_authorized"}`. This happens before the body is read and before the target is looked
  up.
* **Target:** an ACTIVE membership of this company. A disabled user account is accepted (D6);
  `member.account_active` shows it. Pending, removed, unknown and other-company memberships all
  get 404 `{"detail": "No such member.", "code": "member_not_found"}`.
* **Difference from Stage 11.2:** the Stage 11.2 access endpoints still answer 404 for a target
  whose account is disabled. Removal accepts it, so a disabled account's membership can be
  closed.
* Every response, success or error, sets `Cache-Control: no-store`.

## 4. GET `members/{membership_id}/removal/` — the preview

200 body:

```json
{
  "member": {"id": "…", "first_name": "…", "last_name": "…", "email": "…",
             "access_level": "user", "account_active": true, "joined_at": "…"},
  "blockers": [],
  "holdings": {
    "teams": [{"id": "…", "name": "…", "would_be_left_empty": false}],
    "job_roles": [{"id": "…", "name": "…", "slug": "…", "is_active": true}],
    "overrides": [{"code": "leads.view", "effect": "deny", "value": "", "retired": false}],
    "sent_invitations": [{"id": "…", "email": "…", "access_level": "user", "expires_at": "…"}],
    "deals": null,
    "phone_lines": null,
    "report_credit": null
  },
  "not_yet_supported": ["deals", "phone_lines", "report_credit"],
  "handover_options": {"sent_invitations": ["revoke", "take_over"]},
  "version": "<64 lowercase hexadecimal characters>"
}
```

* **`null` means "not tracked by the backend", not "holds none".** `not_yet_supported` names the
  same three keys.
* `sent_invitations` lists pending invitations the member sent that have not expired. Links and
  stored permissions are not shown, but the version covers them.
* `would_be_left_empty` is true when the member is the team's only linked person. Linked members
  whose accounts are disabled count as people.
* `blockers` can contain only `cannot_edit_self` (the caller previewing their own removal).
  `last_admin` is not a preview blocker: an authorised caller is an Admin who is not the target,
  so at least one other active Admin always exists. The rule is still enforced by the service
  (section 7) and tested there with a trusted actor.
* Errors: 403 and 404 as in section 3.

## 5. POST `members/{membership_id}/removal/` — the confirmation

**Request** (JSON only):

```json
{"expected_version": "<the preview's version>", "sent_invitations": "revoke"}
```

* `expected_version` (required) must be exactly 64 lowercase hexadecimal characters. Nothing is
  trimmed: leading or trailing spaces, tabs, non-breaking spaces, a final newline or CRLF are all
  refused.
* `sent_invitations` (optional) is `revoke` (the default) or `take_over`.
* No other field is accepted.

**200 response:**

```json
{
  "id": "<membership id>",
  "status": "removed",
  "teams_left": ["<team id>"],
  "invitations_revoked": ["<invitation id>"],
  "invitations_taken_over": []
}
```

Exactly one of the two invitation lists can be non-empty. The other is always `[]`. The response
contains ids only, never a token or a link.

**Errors** (body `{"detail", "code"}` unless stated):

| Status | Code | When |
|---|---|---|
| 400 | `invalid_request` | Body not a JSON object; `expected_version` missing or malformed; `sent_invitations` not text |
| 400 | `unknown_field` | Any field other than the two above |
| 400 | `invalid_handover` | `sent_invitations` is not `revoke` or `take_over` ("sent_invitations must be revoke or take_over.") |
| 400 | `last_admin` | The target is the last active Admin (reachable only by a trusted service caller, see section 4) |
| 400 | `permission_retired`, `unknown_permission` | `take_over` only: an invitation stores a permission that is now retired or unknown (T4) |
| 403 | `not_authorized` | The caller is not an Admin ("Only Admins can remove members."), or was demoted while the request waited for the company lock ("Only Admins can change membership status.") |
| 403 | `cannot_edit_self` | The caller is the target |
| 403 | `actor_inactive` | The caller was removed, or their account disabled, while the request waited for the company lock |
| 403 | `only_admin_manages_admin` | From the access service; unreachable for an Admin caller |
| 403 | `company_suspended` | The company was suspended while the request waited for the company lock |
| 404 | `member_not_found` | The target is not removable, or was removed meanwhile |
| 409 | `stale_removal_plan` | What the member holds changed since the preview: "What this member holds changed since the preview. Review it again." |
| 415 | (DRF standard `{"detail"}`) | The body is not JSON (form, multipart, plain text). Only an Admin's request gets this far |

The tenant check's 401, 403 and 404 (section 3) come first.

## 6. Order of operations

`remove_member` runs in one `transaction.atomic()`:

1. **Target check** (`removable_member`), else `member_not_found`.
2. **Company row lock** (`SELECT … FOR NO KEY UPDATE`). Every writer of what a member holds takes
   it first.
3. **Suspension check** on the locked row, else `company_suspended`.
4. **Target re-check** under the lock: a removal that committed meanwhile gives 404.
5. **Snapshot:** a fresh `now`, the holdings and their version, all read before anything is
   written.
6. **`set_membership_status(actor, target, "removed")`**, unchanged. It authorises under the same
   lock (Admin only, never yourself, last Admin kept, inactive caller refused), removes the team
   links and writes the audit entries (section 9).
7. **Version comparison (O1).** A mismatch raises `stale_removal_plan`, and the transaction rolls
   back, including step 6.
8. **Invitation handover** of exactly the invitations in the step 5 snapshot (section 10).

The function is wrapped in `retry_on_deadlock`. A deadlock reruns the whole removal from step 1.
The invitation services' own retry does nothing here, because the caller owns the transaction.

## 7. The removal version and stale plans

The version is a SHA-256 over canonical JSON (sorted keys, no whitespace, ASCII, sorted lists,
scheme `removal-v1`) of:

* the member: company, membership id, status, access level;
* each team link: team id and `would_be_left_empty`;
* each held job role id;
* each stored override: code, effect, value;
* each pending, unexpired sent invitation: id, email, access level, stored permissions, job role
  ids, expiry.

A resend changes the expiry and so the version. A revoke, an acceptance or an expiry removes the
invitation from the set.

**Deliberately not covered:**

* display labels (names, emails);
* whether the member's account is active (D6; deactivation takes no company lock);
* whether a held job role is active, or an override's permission retired (both are kept on removal,
  and a catalog sync takes no company lock);
* an invitation's `email_sent_at`, `updated_at` and link digests (token material never feeds a
  value the client sees).

**Stale plans:**

* Any covered change between the preview and the confirmation gives 409 `stale_removal_plan`. The
  membership change already made in step 6 is rolled back.
* An invitation that expires between the preview and the confirmation leaves the set, so the
  confirmation gets 409 (O5).
* An invitation that had already expired at the preview is neither shown nor handed over, and
  stays as it is (O6).

## 8. Authorisation in the service

`remove_member` is called by the API with `Actor.api(membership)`. For any actor:

* A suspended company is refused first (H1/H4), `Actor.system()` included.
* A non-API actor such as `Actor.system()` can remove a member who sent no pending invitations.
  When there are some, the invitation services refuse it with 403 `not_authorized` ("Invitations
  are sent by company members.") and the whole removal rolls back. This follows from the
  invitation services' actor check. No dedicated test covers it; the trusted actor is used only in
  the `last_admin` and suspension tests.

## 9. Team links and audit

* `set_membership_status` calls `unlink_membership`. Every team link of the membership is deleted,
  with one `TeamChangeLog` `member_removed` entry per team.
* A team can be left empty, matching LEO's team that "stays, showing 0 people".
* The removal itself writes one `AccessChangeLog` `status` entry (`active` → `removed`).
* `teams_left` in the response lists the team ids the member was taken off.
* Revoked invitations record `revoked_at` and `revoked_by` (the removing Admin) on the invitation
  row. There is no separate invitation log (D8).

## 10. Invitation handover (our addition)

LEO's documentation does not mention invitations in removal. This handover is our own choice.
Without it, a removed member's invitations would stay pending, and accepting one would fail with
`inviter_not_authorized`.

* **`revoke`:** `revoke_invitation` for each invitation in the snapshot. Its state becomes
  `revoked` and both its links (the copy link and the emailed link) stop working.
* **`take_over`:** `resend_invitation` for each invitation in the snapshot, acting as the removing
  Admin:
  * The Admin's own authority is rehearsed against the stored access level and permissions, in a
    savepoint that always rolls back. A plain User invitation without permissions skips the
    rehearsal.
  * The Admin becomes `invited_by`, the inviter whose authority is checked again on acceptance.
  * Both link digests are replaced, so both old links die once the removal commits.
  * `expires_at` restarts at 48 hours (T3) and `email_sent_at` is cleared.
  * A new invitation email with a new emailed link is queued with `transaction.on_commit`.
  * The new copy link is discarded and never returned (T2). An Admin who needs one resends the
    invitation from Pending Invites.
* An invitation whose stored permission is now retired or unknown cannot be re-issued. The whole
  removal fails with that code (400), and nothing is revoked instead (T4). The Admin can confirm
  again with `revoke`.
* Invitations not in the snapshot, other members' invitations, other companies' invitations, and
  revoked, accepted or expired invitations are not touched.

## 11. Rollback and email after commit

* Everything (status change, team unlinks, audit rows and every invitation change) is in one outer
  transaction. The invitation services' own `atomic()` blocks become savepoints inside it.
* Any failure rolls everything back, including invitations handed over earlier in the same loop.
  The tests cover a failure on the second of two invitations, a rehearsal failure on a later
  invitation, and stale plans.
* Takeover emails are queued with `transaction.on_commit`. Django runs them only after the outer
  transaction commits, and discards them when it rolls back. The PostgreSQL deadlock test confirms
  that a rerun after a deadlock sends one set of emails, none from the failed attempt.

## 12. When email delivery fails

`_send_email` runs after commit. A failure is logged with the invitation id and the exception type
only (no token, no address) and is never raised. So:

* the removal and the takeover stay committed, and the API has already answered 200;
* the invitee has no working link: the old ones are dead and the new copy link was discarded;
* recovery: an Admin resends the invitation from Pending Invites. That issues new links and a new
  email, and returns a copy link to that Admin.

## 13. What removal keeps

* Job-role assignments and stored permission overrides stay on the removed membership (D4).
* The user account is not changed, and the user's memberships in other companies stay as they are.
* Existing sessions are not revoked, but the tenant check refuses this company from the next
  request (404).
* Reactivation is through the Django admin only (D5). It finds the kept job roles and overrides in
  place.

## 14. Django-admin removal compared with the API

| | API (`remove_member`) | Django admin |
|---|---|---|
| Path | Preview, version, confirmation | `set_membership_status` alone (O3) |
| Suspended company | Refused (`company_suspended`) | Allowed |
| Team links | Removed, with `TeamChangeLog` | Removed, with `TeamChangeLog` |
| Sent invitations | Revoked or taken over | Left pending; acceptance fails with `inviter_not_authorized` until someone resends |
| Stale-plan check | Yes | No |

## 15. Not yet supported

* Deals, phone lines and report credit are not modules of this backend yet. The preview shows them
  as `null` and lists them in `not_yet_supported`.
* No endpoint, field or table hands them over. The "Their line" step and report-credit
  reassignment have no backend behaviour.
* Their handover is deferred until those modules exist.

## 16. Known limitations

* **No record of the previous inviter (D8, T7).** A takeover overwrites `invited_by`. Only the
  current inviter is kept on the invitation row; there is no historical record of who sent it
  before.
* **Permission-catalog race window (R1), documented, not fixed.**
  * The takeover rehearsal locks the stored permission rows (`FOR SHARE`) inside a savepoint that
    always rolls back.
  * A catalog sync that **arrives after** the rehearsal is not blocked. It can retire the
    permission and commit while the removal is still open. The removal then commits an invitation
    whose acceptance later fails with `invitation_cannot_be_applied` (`permission_retired`).
  * A sync that was **already waiting** during the rehearsal stays blocked until the removal
    commits. In PostgreSQL its wait moves from the savepoint's transaction id to the removal's
    top-level transaction id, which was observed in the tests.
  * Closing the window would mean changing the invitation services or holding catalog locks to the
    end. Both are outside Stage 11.3.
* **Retired permissions are not in the version.** A removal can fail with 400 `permission_retired`
  even though the preview showed nothing wrong.
* **R2:** the company lock is held for the whole takeover, so a long takeover delays other writers
  in that company.
* **R3:** a send-link request that finds its link replaced by a takeover sends nothing, but still
  counts against the `invitation_send_link` throttle.
* **R4:** an invitee who opens an old link while the takeover commits gets `invitation_not_found`
  and has to wait for the new email.
* **Expiry boundary:** an invitation that expires between the snapshot and its takeover, within the
  same transaction, is still renewed, because only the snapshot decides.

## 17. Query counts (measured on SQLite; enforced as test caps)

These caps are copied from the test assertions.

| Request | Cap | Test |
|---|---|---|
| GET preview, nothing held | ≤ 7 | `test_removal_preview.py::test_the_query_count_does_not_grow_with_holdings` |
| GET preview, 3 teams, 3 job roles, 3 overrides, 3 invitations | exactly the empty count + 1 | same test |
| POST `revoke`, Admin target, no invitations | ≤ 21 | `test_removal_confirm.py::test_the_query_count_is_fixed_plus_a_constant_per_invitation` |
| POST `revoke`, per invitation | ≤ 8 | same test |
| POST `revoke`, non-Admin target, no invitations | ≤ 20 | same test |
| POST `take_over`, no invitations | ≤ 21 | `test_removal_takeover.py::test_the_query_count_is_fixed_plus_a_constant_per_invitation_of_each_kind` |
| POST `take_over`, per plain invitation (User, no permissions) | ≤ 7 (`PLAIN`) | same test |
| POST `take_over`, per rehearsed invitation | ≤ 40 (`REHEARSED`) | same test |

Both POST tests also assert that the count is linear in the number of invitations, plus one query
for the invitations' job roles, read once. Removing an Admin target costs one more query than a
non-Admin target, for the last-Admin check. The rehearsal creates and rolls back a throwaway
account, membership and access changes. The caps also passed on PostgreSQL as part of the full
suite.

## 18. Tests and evidence

**SQLite (in-memory, no database creation or reset):**

* `test_removal_preview.py`: holdings, version coverage and exclusions, authorisation, tenant
  isolation, OpenAPI, query count.
* `test_removal_confirm.py`: removal and revocation, refusals, stale plans, rollback after a
  partial revocation failure, preservation checks, strict body validation, 415s, suspension
  (N2–N4), query count.
* `test_removal_takeover.py`: takeover across access levels, permissions and job roles; old links
  dead; new link previews and accepts; email only after commit; rollback on a second-invitation
  failure and on a rehearsal failure; stale plans without emails; expiry; isolation; legacy
  invitation without an emailed link; disabled target; refusals; email failure after commit; no
  tokens in response, database or logs; OpenAPI; query counts.
* Mutation checks (each applied, run and restored, with hashes verified):
  * Phase 2 hardening: no suspension check (6 tests failed), trimming re-enabled (7), length
    bounds removed (3), JSON-only parser removed (3).
  * Phase 3: takeover loop does nothing (12), revokes instead (13), no outer transaction (15),
    takeover before the version check (2), expired invitations included (3).
  * The missing re-check of the target under the lock was **not** caught on SQLite. It is caught
    on PostgreSQL (PG-M1 below).

**PostgreSQL** (`leo_crm_test`, 127.0.0.1:5433, PostgreSQL 18.6, database OID 16689 before and
after every run; reused with `--reuse-db`, never created or dropped):

* `apps/members/tests/pg/test_pg_removal.py`, Phase 2 races (11 tests):
  * two Admins removing the same member;
  * two Admins removing each other;
  * the caller demoted (`not_authorized`), removed or disabled (`actor_inactive`) while waiting;
  * the company suspended while waiting;
  * the target's account disabled meanwhile (removal still succeeds);
  * an access-level, team, job-role or override change while waiting (409).
* `apps/members/tests/pg/test_pg_removal_takeover.py` (15 tests):
  * S1: acceptance first (409); takeover first kills the old emailed and copy links.
  * S2: send-link first or takeover first.
  * S3: another Admin's resend first or takeover first.
  * S4: retirement first; the R1 window; a sync waiting during the rehearsal; two stored codes
    and a sync never deadlock.
  * S5: lock order (company first, no permission lock held after the rehearsal); a real deadlock
    reruns the whole removal with no email from the failed attempt; with retry off the deadlock
    reaches the caller and nothing changes.
* Results:
  * members PostgreSQL tests: 26 passed;
  * concurrency set (members, access, invitations and teams concurrency modules): 10 separate
    sequential runs, each 204 passed;
  * full PostgreSQL suite: 2721 passed, 0 failed, 0 skipped.
* PostgreSQL mutation checks (each applied to `removal.py`, run against the members PostgreSQL
  tests, restored, and the original SHA-256 verified):

  | Mutation | Result | Caught by (among others) |
  |---|---|---|
  | PG-M1: no target re-check under the lock | 3 failed, 1 error | two Admins removing the same member; access-level change while waiting; S5 lock order |
  | PG-M2: no company lock | 10 failed, 1 error | both two-Admin races; suspension while waiting; all four holding changes; S1 and S3 first-wins; S5 lock order |
  | PG-M3: version computed before the lock | 8 failed, 2 errors | both two-Admin races; all four holding changes; S1 and S3 first-wins |

## 19. Evidence limitation: unexplained errors in the mutation runs

The three PostgreSQL mutation runs reported pytest **errors** in addition to their failures:
1 for PG-M1, 1 for PG-M2 and 2 for PG-M3.

* The mutation script kept only each run's summary line and the names of the failed tests, not
  the full output. Which tests errored, and why, is **unknown**.
* The mutations were not rerun, so the errors remain unexplained. Nothing is concluded about their
  cause or their effect.
* Each mutation counts as caught on the basis of the named failing tests listed above, not on the
  errors.
* After every mutation run, the preflight found the same database OID, all 46 migrations applied,
  and no leftover test connections.

The normal runs (members, the 10 concurrency runs and the full suite) reported no errors.

## 20. Files

New app `apps/members/`:

* `__init__.py`, `apps.py`
* `removal.py`: holdings, version, preview, `remove_member`
* `serializers.py`, `views.py`, `urls.py`
* `tests/conftest.py`, `tests/test_removal_preview.py`, `tests/test_removal_confirm.py`,
  `tests/test_removal_takeover.py`
* `tests/pg/__init__.py`, `tests/pg/conftest.py`, `tests/pg/support.py`,
  `tests/pg/test_pg_removal.py`, `tests/pg/test_pg_removal_takeover.py`

Modified:

* `config/settings/base.py`: `"apps.members"` in `INSTALLED_APPS`
* `config/urls.py`: the members routes under `/api/v1/companies/{company_id}/`
* `docs/stage9-invitations-implementation-note.md`, `docs/stage11-2-member-access-management-implementation-note.md`:
  cross-references to this note

No migration, model change or change to another app's code.

## 21. Unresolved questions

* What each step of LEO's removal flow shows and asks. Only its purpose and "access ends at the
  last step" are documented.
* How deals, phone lines and report credit are handed over in LEO. This waits for those modules.
* Whether LEO does anything with a removed member's pending invitations. Our handover is an
  implementation choice.
* Whether LEO keeps a removed member's job roles and permissions for a later reactivation (D4 and
  D5 are our decisions).
* The cause of the unexplained mutation-run errors (section 19).
