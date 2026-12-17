# Stage 8.1: pending-member permission escalation

## Root cause (verified by tests that failed before the fix)

The grant ceiling compares the target's permission values before and after a change. Both
callers resolved the target as inactive unless its status was `active`, and an inactive member
resolves to nothing. For a pending member "before" and "after" were therefore both all-off and
the ceiling never applied. A non-Admin access manager could, beyond their own authority:

* store grants (`set_permission_override[s]`);
* clear a deny (`clear_permission_override`);
* raise the access level (`change_access_level`).

It all took effect when an Admin activated the member.

## Invariant

A non-Admin never stores on a pending membership anything that would give it more than they
hold. A membership is not activated for the first time while a stored grant exceeds its
grantor's current authority.

## Write time

A pending member is judged by what it **would** hold once active. Otherwise the rules are those
for active members: registry and resolver semantics, choice rank, Read Only clamp, Admin-only
and Admin-grant-only restrictions.

## First activation

`_assert_pending_grants_authorized` in `apps/access/services.py`, run by
`set_membership_status` for every actor, Django admin and system included. A grant that would
give the member something stands only if:

| Grantor | Stands when |
|---|---|
| none (system, or operator without a membership) | always |
| platform operator who has a membership (change log source `django_admin`) | always |
| member who is an active Admin | always |
| active non-Admin | holds `team.manage_access` and at least the granted value, and the permission is not Admin-grant-only |
| anyone else | never |

Otherwise the call fails with `unauthorized_pending_grant`, naming the codes. Status, audit
log and overrides are unchanged. An Admin clears the grant (and may grant it again) through
the existing services, then activates. Granting the same value again without clearing is a
no-op and does not change the grantor.

## Engineering decisions (not LEO behaviour; change if wanted)

* "First activation" means `joined_at` is empty. This covers pending -> removed -> active.
  Former members keep their overrides without a new check, as before.
* Retired permissions are checked too, because their grants return with the permission. A
  code no longer in the registry can only be vouched for by an Admin's grant.
* Only **grants** are re-checked at activation. An access level or a cleared deny is checked
  when the manager makes the change, not again if that manager later loses authority.
* A grant that gives nothing at activation (equal to the baseline, or clamped by Read Only)
  does not block. If it wakes through a later level change, that change is authorized then.
* A grant by an Admin who has since left or been demoted no longer vouches.

## Schema

No change. `granted_by` and `AccessChangeLog.source` already record provenance.

## Concurrency

No new lock and no change in lock order. Override writes, status changes and every change to a
grantor already take the company row lock first, so activation sees them wholly or not at all.
The grantors' overrides are read in one statement, so a catalog sync (which does not take the
company lock) is also seen wholly or not at all, as in Stage 7.4. Deadlock retry is unchanged.

## Tests

* `apps/access/tests/test_pending_grants.py`
* `apps/access/tests/pg/test_pg_pending_grants.py`

## Not covered

* Data written before this fix: an already **active** member who was escalated keeps the
  grant. Review grants whose change-log source is `api` and whose actor is not an Admin.
* The Django admin cannot edit overrides, so a blocked activation must be resolved through the
  services; there is no access-management API yet.
* Stage 9 (invitations) must activate members through `set_membership_status`. It should also
  expect `unauthorized_pending_grant` when an invitation is accepted.
