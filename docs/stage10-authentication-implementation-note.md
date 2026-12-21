# Stage 10 – Authentication and Identity (implemented, Steps 1–8; development migration pending)

## Step 1: foundation (done)

* `apps/common/tokens.py`: shared 256-bit token helpers (digest only is stored). `apps/invitations/tokens.py`
  re-exports them unchanged.
* `accounts.User.email_verified_at` (nullable). NULL = not verified. Verification is supported but is NOT a
  general login requirement (see Step 2 and Step 3).
* `authn.EmailToken`: one-time verify-email / password-reset links (24 h / 30 min), digest only, one live token per
  user and purpose, a new token retires the old. Services lock the user row, then the token rows, always in that order.
* JWT: refresh rotation with blacklisting (`rest_framework_simplejwt.token_blacklist`).
* Cache: `REDIS_URL` set -> Redis; unset -> local memory (development/tests only). `config.settings.prod`
  REQUIRES a valid `redis://`, `rediss://` or `unix://` URL and refuses to start when it is missing, empty or malformed. Throttle scopes: `auth_public` 10/min, `auth_email` 5/hour.

## Existing accounts (development superusers)

Email verification is not required to sign in, so existing accounts (including development superusers) sign in
without it after Step 3. The approved decisions:

* Email verification is supported (`POST /api/v1/auth/verify-email/`, resend endpoint).
* Self-registered accounts prove ownership through the registration completion link and are created verified.
* Invited users sign in without email verification; accepting an invitation never verifies the address.
* Existing accounts do not need verification to log in.

Nobody is verified automatically. To record verification for existing accounts anyway, run, deliberately:

    manage.py verify_existing_accounts                              # dry run: lists unverified active accounts
    manage.py verify_existing_accounts --email you@example.com --apply
    manage.py verify_existing_accounts --all-superusers --apply

It never touches passwords, `is_active` or the staff/superuser flags, refuses `--apply` without a selector, and
refuses unknown or inactive addresses (nothing is changed then).

## Rollback note

Reversing `accounts.0004` drops `email_verified_at`; re-applying restores the column empty, so verification
timestamps are lost and `verify_existing_accounts` must be run again.
Reversing `accounts.0006` (step 6) drops `Company.created_by`; no company is deleted, but re-applying restores the
column empty, so every account's self-service creation count starts again at 0.
Reversing `invitations.0002` (step 8) drops `Invitation.email_token_digest`; every invitation and its copy link stay,
but emailed links issued meanwhile stop working and, after re-applying, every invitation behaves as legacy (copy link
only) until a resend or send-link emails a new link. Revert the Step 8 code together with it: the Step 8 code reads
the column.

## Step 2: verification, provisioning, registration (done)

LEO's observed onboarding is invitation-based; workspaces are set up by the vendor. Everything below that is not
an invitation is OUR implementation choice, not confirmed LEO behavior.

* Email verification is separate from login: nothing requires `email_verified_at` to sign in, and accepting an
  invitation never sets it.
  * `POST /api/v1/auth/verify-email/` `{token}` -> 200 `{"email_verified": true}`; 400 invalid_token, 410
    token_used / token_expired, 403 account_inactive.
  * `POST /api/v1/auth/resend-verification/` `{email}` -> always 202 with the same body (unknown, inactive, verified,
    unverified and rate-limited addresses are indistinguishable). Limits: 5/hour per client (`auth_email`) and 3
    emails/hour per address (shared cache).
* `apps.accounts.provisioning.provision_workspace(owner, name, timezone)`: a NEW trial company with the owner as
  its active Admin, built through `record_membership_created` / `change_access_level` / `set_membership_status`
  (system actor). It cannot target an existing company. Operator command: `manage.py create_workspace
  --owner-email ... --name ... [--timezone ...] [--apply]` (dry run by default).
* Registration is EMAIL-FIRST and two steps, and exists only when `SELF_REGISTRATION_ENABLED=True` (default False; both
  endpoints are a plain 404 otherwise, with no validation hints). Our own addition, not confirmed LEO behavior.
  * `POST /api/v1/auth/register/` `{email}` -> always 202, same body for every address. It stores only a
    `PendingRegistration` (address + digest of a 256-bit token, 24 h, single use) and emails a link. It creates NO
    account, company, membership or audit entry. An address that already has an account gets the same 202 and nothing
    else (no email, no change). One live link per address (a newer request retires the older). Limits: 10/hour per
    client, 3 emails/hour per address.
  * `POST /api/v1/auth/register/complete/` `{token, password, first_name, last_name, workspace_name, timezone}` -> 201.
    Whoever holds the emailed link chooses the password; the account is created with `email_verified_at` set (the link
    proves the mailbox) and a NEW workspace via `provision_workspace`. One transaction; any refusal leaves the link
    unspent. Errors: 400 invalid_token / invalid_password / invalid_name / invalid_timezone, 410 token_used /
    token_expired, 409 account_exists (an account appeared meanwhile, e.g. through an invitation).
  * Why: the earlier one-step design let a stranger register someone else's address with a password he chose.
* Email normalization: every path (manager, `save()`, invitations, resend, registration) uses
  `accounts.managers.normalize_email` (NFKC, strip, lower). PostgreSQL also enforces a case-insensitive unique index
  `accounts_user_email_ci_unique` on `lower(email)`, so a second spelling is refused even by `bulk_create` or raw SQL.
  (The database index folds case only; NFKC folding is done by the application paths.)
* Migration `authn.0002_pendingregistration` (additive; reversing it only discards unspent links).

Known limits (documented, not hidden): a request that races a completion can leave one extra link for an address that
just became an account; using it gives 409 account_exists and creates nothing. Response timing can still differ slightly between known and unknown addresses
because the email is sent in-process (move to a background job when one exists). Invitations are unchanged: an inviter who copies the link can still accept it as the invitee (to be revisited when
invitations are integrated). Invitation acceptance for an existing account does not require a verified
email (a decision for later).

## Step 3: login, refresh rotation, logout, session revocation

These are our own engineering choices, not confirmed LEO behavior.

**Endpoints** (all under `/api/v1/auth/`, public, `Cache-Control: no-store`, tokens in the JSON body):
`POST login/` (email + password), `POST refresh/`, `POST logout/` (204, idempotent, reveals nothing).
Email verification is **not** required to sign in. Public logout-all is deferred; the internal
`sessions.revoke_all_sessions(user)` exists for Step 4.

**Tokens.** Access 15 minutes, refresh 7 days, absolute session cap 30 days (`AUTH_SESSION_MAX_DAYS`)
carried by the `sst` (session start) claim, which rotation preserves. The `cv` claim must equal
`User.credentials_version` (migration `accounts.0005`, additive, default 0), checked on every
access-token request (`SessionJWTAuthentication`) and on refresh. No workspace, permission or email
claims: access is resolved per request from current memberships, so one account works in every workspace.

**Refresh.** One transaction locks the user row, then the outstanding-token row, then checks
active/owner/not-blacklisted/version/cap. A spent token returns 401 `token_invalid` and logs a warning
(user id and jti only); other sessions are not revoked. Stock SimpleJWT's refresh serializer was not
used: it can issue two successors for one token and fails with a 500 for a deleted user. SimpleJWT's
`OutstandingToken.token` normally stores the raw refresh token; we store its SHA-256 digest.

**Throttling.** 10 logins/client/min, 30 refresh+logout/client/min; failed logins 5 per client+email and
20 per email per 15 minutes (cache counters keyed by digests, never the address). `NUM_PROXIES` now
defaults to 0 so `X-Forwarded-For` cannot be spoofed to dodge limits; set it correctly behind a proxy.

**Migration note.** Reversing `accounts.0005` drops `credentials_version` (resets all to 0).

**Operations / risks.** Counters and throttles need Redis in production to be shared across workers.
Schedule `manage.py flushexpiredtokens`. Access tokens can live up to 15 minutes after logout of the
refresh token (revoke-all/version bump ends them immediately). Two tabs refreshing simultaneously make
one fail (the frontend should serialize refreshes). Django admin login is separate.

## Step 4: password reset, password change, password security

Our own engineering choices, except the 30-minute reset link (documented LEO behavior).

**Every password change ends every API session, whatever the path.** `accounts.User.save()` writes a real
password change (`set_password`, `set_unusable_password`, or a newly assigned hash) together with
`credentials_version = credentials_version + 1` in ONE UPDATE: the API, the Django admin password form,
`manage.py changepassword` and shell code all go through it. The database computes the increment, so concurrent
changes add up (+2, never +1). No migration and no trigger (decision D1).

* "Changed" means the hash differs from the one the instance LOADED. A save that does not change the password
  never writes `password` or `credentials_version` (and a full save never writes `email_verified_at`), so a stale instance (an admin profile edit loaded before a
  reset, any full save) cannot put back an old hash or undo a revocation.
* Hash upgrades (Django re-hashing the same password at login after a hasher change) are not changes: no
  increment, sessions stay. The upgrade is written only if the stored hash is still the verified one, so it can
  never restore a password changed meanwhile.
* `QuerySet.update()`, `bulk_update()` and raw SQL bypass the model; an architecture test
  (`apps/authn/tests/test_credentials_architecture.py`) forbids writing either column that way outside
  `accounts/models.py` and `authn/sessions.py`. DBAs editing the database directly are not covered.
* Django admin's own browser sessions already end on a password change (Django ties them to the hash).

**Endpoints** (under `/api/v1/auth/`, `Cache-Control: no-store`):

* `POST password/forgot/` `{email}` -> always 202 with the same body. Emails a one-time 30-minute link
  (`PASSWORD_RESET_URL?token=...`) only to an active account; a new link retires the previous one; accounts without a
  usable password get one too (that is how an owner sets one). Limits: 5/hour per client (`auth_email`), 3 emails per
  address per hour (`PASSWORD_RESET_EMAILS_PER_ADDRESS_PER_HOUR`).
* `POST password/reset/` `{token, password}` -> 200 `{"password_reset": true}`; it does NOT sign in. Errors: 400
  invalid_token / invalid_password (Django's validators), 410 token_used / token_expired, 403 account_inactive. All or
  nothing: a refused password leaves the link usable. On success: password set (version +1), every refresh token
  blacklisted, `email_verified_at` set if it was empty (the link proves the mailbox, D2), the address-wide failed-login
  count and the resetting client's count cleared (D3), the owner notified (D4).
* `POST password/change/` (signed in) `{current_password, new_password}` -> 200 with a NEW token pair for this device
  (D5): every other session and this device's old tokens end. Errors: 400 invalid_current_password / invalid_password,
  401 without a valid session, 429 too_many_attempts after 5 wrong current passwords per account per 15 minutes
  (`PASSWORD_CHANGE_FAILURES_PER_USER`), 429 throttled at 10/hour per account (`auth_password_change`).

**Notifications** ("Your LEO CRM password was changed") go out after commit for API resets and changes only, never
contain a password or token, and a delivery failure only logs the exception type: the change and the revocation stand.

**Locks**: USER row -> EMAIL TOKEN row -> OUTSTANDING (refresh) TOKEN rows, as in refresh and revocation. Reset takes
the first two in `consume_token`; change locks the user row; model saves lock the user row through their UPDATE. Both
services retry after a deadlock. PostgreSQL tests with real overlap cover reset vs refresh (both orders), two resets of
one link, reset vs a new link (both orders), change vs refresh, admin-style save vs refresh, two concurrent password
changes, a stale profile save during a reset, and a real deadlock retried; a reversed lock order fails the deadlock test.

**Known limits**: the forgot endpoint sends mail in-process, so a real account still answers slightly slower (as
resend; fix with a background job). Failed-login counts of other clients for the address cannot be found and lapse
with their window. A stale full save can still overwrite ordinary columns (e.g. `is_active`, names); only `password`,
`credentials_version` and `email_verified_at` (left out of every full save; written only when named in
`update_fields`) are protected.

## Step 5: the signed-in person's profile and workspaces

LEO documents `/auth/me` and that one login can belong to several workspaces; the shapes and rules below are our own
engineering choices, not confirmed LEO behavior.

**Endpoints.** A JWT is required; every response, errors included, is `Cache-Control: no-store`; no endpoint takes a
user id (everything is read from the signed-in user).

* `GET /api/v1/auth/me/` -> `{id, email, first_name, last_name, full_name, phone, email_verified, created_at,
  last_login}` (`email_verified` is true/false). Never the password hash, the credentials version, the staff/superuser
  flags, groups or Django permissions. Not throttled.
* `PATCH /api/v1/auth/me/` (a JSON object; form and multipart bodies get 415) changes `first_name`, `last_name` and/or
  `phone` and answers like GET. Names are NFC-normalised and trimmed, at most 150 characters, without control
  characters, line breaks or bidirectional overrides; the first name is required, the last name and the phone can be
  cleared (D4). Phone (D5): digits, spaces and `+ ( ) - .` only, 7 to 15 ASCII digits, at most 32 characters, stored as
  entered (only surrounding spaces removed). Errors are `{detail, code}` (plus `fields` naming the offending fields):
  400 `email_change_not_supported` (any `email` key, D7), `unknown_field` (any other key: password, is_active,
  is_staff, credentials_version...), `empty_update`, `invalid_request`, `invalid_first_name`, `invalid_last_name`,
  `invalid_phone`; 403 `account_inactive`; 429 `throttled` with `Retry-After` after 30 edits per account per hour
  (`auth_profile`).
* `GET /api/v1/auth/me/workspaces/` -> the caller's ACTIVE memberships, paginated (25):
  `{id, name, slug, status, timezone, membership: {id, access_level, joined_at, job_roles: [{id, name, slug}]}}`
  (the item is the company; `membership` is the caller's own). Active job roles only, by name; ordered by company name
  (case-insensitive), then id. Pending and removed memberships are not listed. Suspended workspaces are, with their
  status (D3); opening one still gets the tenant check's 403. Four queries whatever the number of workspaces.
* `GET /api/v1/companies/{company_id}/me/` (any active member) -> `{company: {id, name, slug, status, timezone},
  membership: {...as above}, permissions: {code: value}}`. The caller's OWN context only (D2); other members' access
  is for the members list (Step 7) to decide. `permissions` holds every registered code with the value the server
  enforces: it comes from `drf_permissions.effective_permissions`, the same resolver call the permission check makes
  (`resolver.get_effective`, once per request); there is no second calculation. Hiding things in the interface stays
  cosmetic. Tenant rules unchanged: 404 for non-members, pending and removed members and unknown companies; 403 for a
  suspended company (body `{"detail": "This company is suspended."}`, as on every company endpoint).

**Active workspace** selection stays on the client: the company id in each URL (D8). There is no server-side "last
workspace" and no migration.

**Profile write safety.** `accounts.services.update_profile` is ONE conditional UPDATE of exactly the named columns,
`WHERE id = <user> AND is_active`. It never writes the password, the credentials version, the verification date or the
active flag, and it does not bump the version (every session stays). A deactivated or deleted account gets 403
`account_inactive` and nothing is written, also when the deactivation commits while the edit waits (PostgreSQL re-checks
`is_active` on the committed row). It takes no explicit lock and holds none while waiting, so it cannot be part of a
deadlock and needs no retry. A plain full `save()` of the request's user would instead write back the `is_active` loaded
when the request began and re-activate an account deactivated meanwhile (Step 4's model already keeps a stale save from
restoring a password, a version or a verification).

PostgreSQL tests with real overlap: an edit waiting for a reset, a revocation, a verification and a deactivation; an edit
and a refresh in both orders; two edits at once; the workspace list and the company context answering at once (with
the committed state) while an access change holds its locks. Mutation checks: replacing the conditional UPDATE with a
plain full save, or dropping `AND is_active`, fails the deactivation race.

**New passwords: at least 10 characters (D6, cross-cutting).** `MinimumLengthValidator` now has `min_length: 10`, so
every path that sets a password through `validate_password` requires 10: registration completion, invitation acceptance,
password reset, password change, the Django admin add-user and password forms, and `manage.py changepassword` (all
tested), plus interactive `createsuperuser` (Django's own check, not separately tested). Login never validates: existing
shorter passwords keep signing in, and nobody is forced to reset. 10 matches the frontend; it is not the 15 characters
NIST SP 800-63B-4 asks for when a password is the only factor. Not covered: `createsuperuser --noinput` with
`DJANGO_SUPERUSER_PASSWORD`, which Django does not validate (an operator path).

**Known limits.** A stale full save elsewhere (a Django admin user form opened earlier) can still overwrite a name or
phone edited meanwhile (Step 4's limit for ordinary columns). The profile throttle needs the shared cache (Redis) in
production; a Redis outage fails PATCH like the other throttled endpoints, while the GET endpoints do not use the cache.
The suspended-company 403 body carries no `code` key (existing tenancy behavior, unchanged).

## Step 6: creating another workspace

LEO confirms that one login can belong to several workspaces; how a workspace comes into existence is not documented
(observed workspaces are set up by the vendor). Self-service creation and every rule below are our own engineering
choices, not confirmed LEO behavior.

**Endpoint.** `POST /api/v1/auth/me/workspaces/` (a JWT; a JSON object `{name, timezone?}`; form and multipart bodies
get 415) -> 201 with exactly the item `GET /api/v1/auth/me/workspaces/` lists for it: a new `trial` company with a
generated slug and the caller as its active Admin. The same access token opens it at once (no workspace claims).
Every response is `Cache-Control: no-store`. GET is unchanged and unthrottled.

* Off unless `WORKSPACE_CREATION_ENABLED=True` (default False, D1): 404 `{"detail": "Not found."}` before anything
  else is read or counted.
* 400 `invalid_name`, `invalid_timezone`, `unknown_field` (any key but `name` and `timezone`, such as `created_by`,
  `company_id`, `slug`, `status`, `access_level`; `fields` names them), `invalid_request` (not an object).
* 403 `email_not_verified` (D2: a verified email is needed to create a workspace; signing in still never needs it),
  `workspace_limit_reached`, `account_inactive` (disabled after the sign-in check).
* 429 `throttled` with `Retry-After` after 5 POSTs per account per hour (`workspace_create`, D4); refused attempts count.

**Who created it: `Company.created_by`** (migration `accounts.0006_company_created_by`, D3). A nullable foreign key to
the account, `PROTECT` like every other link to an account, indexed, not editable in forms (read-only in the Django
admin, so nobody can reset a count by clearing it). Only this endpoint sets it (D6): registration
(`complete_registration`), the operator command `create_workspace` and every workspace from before step 6 keep NULL. No
backfill. `provision_workspace` gained a keyword-only `created_by` (only ever the owner); nothing else in it changed.

**The limit:** at most `WORKSPACE_CREATION_LIMIT` (3) workspaces created through the endpoint per account, over its
lifetime: `Company.objects.filter(created_by_id=<account>).count()`. Not the company's status, not the account's
membership, access level or removal: a created workspace that leaves `trial`, where the creator was demoted or removed,
still counts. Workspaces created by others, and NULL ones, never count. Registration and operator workspaces are not
limited.

**Transactions and locks** (`accounts.provisioning.create_additional_workspace`). One transaction: lock the account's
row (`FOR NO KEY UPDATE`, holding nothing else), re-check that it is active and verified, count, then
`provision_workspace(..., created_by=account)` inside the same transaction. Lock order: the account row, then only rows
this transaction creates (the company; the access services' company-then-membership locks on it). The lock serializes
creations by one account: a second one waits, then counts again and sees the first one's company, so parallel requests
cannot pass the limit. It does not conflict with the `KEY SHARE` lock other transactions take when they insert rows
pointing at the account (an invitation acceptance adding a membership), so those do not wait. Refresh and password
change lock the account row first too and touch no company, so they only queue. The only other wait is on an
uncommitted company with the same slug, which the existing savepoint loop then skips. The retry decorator sits on this
outermost call; a deadlock reruns all of it (the one inside `provision_workspace` does nothing within it).

PostgreSQL tests with real overlap: two creations at 2 of 3 (one wins; the second waited for the account row); five
creations queued at once (exactly three made); creation and deactivation in both orders; creation and refresh, creation
and password change, in both orders; an invitation acceptance and a registration completion that do not wait for a
creation; the same name by two accounts (`acme`, `acme-2`); a real deadlock (a rogue session holding the slug, then
asking for the account row) retried once. Mutation checks: without the account lock an account reaches 4 workspaces;
without the active re-check a creation waiting for a deactivation goes through; counting active Admin memberships
instead of `created_by` fails the demotion, removal, other-creator and NULL scenarios.

**Workspace names (D5).** `clean_name`, shared by this endpoint, registration and `create_workspace`, still collapses
whitespace runs (tabs, line breaks, NEL, U+2028/2029) to one space as before; what is left may not contain the
characters refused in profile names since step 5 (`validators.has_forbidden_characters`: other controls, lone
surrogates, bidirectional embedding/override/isolate controls) -> `invalid_name`. No normalization was added, so stored
names do not change. Step 5's profile rule now uses the same helper, unchanged.

**Migration.** `accounts.0006` adds the column (catalog-only, no rewrite), its deferred foreign key and its index.
Reversing drops them and every company row stays, but attribution is lost: after reapplying, every count is 0.

**Known limits.** The limit is lifetime and there is no way yet to raise it for one account. The audit entries of the
new membership are written by the system actor (the caller has no membership before the workspace exists);
`created_by` records the person. The 405 `Allow` header lists POST even while creation is off.

**H1** (an invitation link copied by someone else let them set the invitee's password) was not touched in this step;
it is resolved in Step 8 below. Step 6 only keeps an unverified account from creating workspaces.

## Step 7: the company's members list

LEO shows a Team page whose member rows carry name, email, job roles, phone-line count, an "Own leads only" badge, last
login and an access selector, and lets admins and managers change members' access. Who may open that page is not
documented. The split below (everyone sees names and job roles, only `team.manage_access` sees access) is our decision,
and `team.manage_access` itself is our inference ("admins and managers set access for others").

**Endpoints** (read only; any active member; `Cache-Control: no-store` on every response):

* `GET /api/v1/companies/{company_id}/members/` -> paginated (25), ordered like Teams by first name, last name,
  email, membership id.
* `GET /api/v1/companies/{company_id}/members/{membership_id}/` -> one member, the same item as in the list.

Only ACTIVE memberships of ACTIVE accounts are members here (D6): pending, removed and disabled accounts are not listed
and their detail is 404. Errors are the usual tenant ones: 401 (no or invalid token), 404 (not an active member,
unknown company, a member id of another company or not listed), 403 for a suspended company, 405 for any write.

**Fields.** Every active member gets the basic item `{id, first_name, last_name, full_name, job_roles: [{id, name,
slug}]}` (`id` is the membership id; active job roles of this company, by name; `[]` when none). A caller whose
effective permissions include `team.manage_access` (every Admin; a User with that grant; never Read Only, whose clamp
forces it off; never a job role) gets the access item instead: the basic fields plus `email`, `access_level`,
`joined_at`, `last_login` and `permissions` (D1, D2). The choice uses `drf_permissions.effective_permissions`, the same
per-request resolver call the permission check makes, so a grant, a revocation or a demotion changes the view on the
next request (the token carries no permission claims). The basic serializer has no sensitive field at all: nothing is
serialized and then hidden. The caller's own row follows the same rule (D4); `/companies/{id}/me/` is unchanged.

**Permissions** are each member's EFFECTIVE values (D7): `resolver.get_effective_many(memberships)`, which reads the
overrides of the whole page in one query and calls the same `resolve_values` as `get_effective` (Admins and non-active
memberships need no rows), so Admin, User, Read Only clamp and retired-permission handling are identical. Stored
grant/deny rows are never shown.

**Isolation.** `MemberViewSet` is a `CompanyReadOnlyModelViewSet`: the URL's company is resolved by `resolve_tenant`,
the queryset (`accounts.services.active_members`) is scoped to it in `get_queryset` and again around
`filter_queryset`, and `IsActiveCompanyMember.has_object_permission` checks the object's company on the detail too
(a mutation check that removed the queryset scoping still got 404 on another company's member from that second guard).
Counting and paging run on the scoped queryset. Job roles are prefetched filtered by this company and active status.

**Queries:** 6 for a basic caller or an Admin, 7 for a User manager (sign-in, tenant, caller's overrides when not
Admin, count, page with users, job roles, page overrides when the access view is served), whatever the page size.

PostgreSQL tests with real overlap: the list answers at once (committed state) while a level change or an override
change holds its locks, and shows it on the next request; a revocation or grant of the caller's own
`team.manage_access` committed meanwhile switches the view on the next request.

**Not in this step (D5):** changing access, overrides or removing members over the API (LEO's removal wizard needs
deals, phone lines and reports); avatars and phone lines (not built). Known inconsistency left as it is: the Teams
`unassigned-members` list does not exclude disabled accounts.

H1 (invitation-link ownership) is resolved in Step 8.

## Step 8: invitation integration and the H1 fix

**H1, the root cause.** Stage 9 issued one invitation token. It was returned to the inviter (to copy the link) AND
emailed, and `accept_invitation` let any anonymous holder of it create the invited address's account with a password
of their choosing. Holding the token proved nothing about the mailbox, because the inviter (or anyone the copied link
reached) had it: they could establish the invitee's credentials. Existing accounts were not affected (they had to
sign in; `login_required`).

**The fix: two links.** Migration `invitations.0002_invitation_email_token_digest` adds one nullable, unique
`CharField(64)`, `email_token_digest`. It depends on `invitations.0001_initial` and is additive: existing rows stay
NULL and their copy link is untouched.

* COPY link (`token_digest`): returned once in the create/resend response, as before. It may be used only by the
  owner of an EXISTING account, signed in, whose email is the invited one. With no account for the address it answers
  403 `email_confirmation_required`; nothing is created.
* EMAILED link (`email_token_digest`): only ever sent to the invited address, never in a response or a log. It alone
  may create the invitee's account (anonymous, with a password), and it also works for a signed-in matching account.
* Both are single use (acceptance ends the invitation), die on resend (both rotated) and on revoke, and expire with the
  invitation (48 hours). Lookups match either digest in one indexed statement; under the locks the digest of the
  matched column is checked again, so a resend or send-link that committed in between kills the link the caller holds.

**Experience.** New invitee: opens the emailed link, preview says `create_account`, chooses a password, joins, and the
email is recorded as verified. Existing account holder: preview says `sign_in`; they sign in and accept with either
link (their password is never touched). Signed in as someone else: `email_mismatch` (403), nothing revealed. Someone
holding only a copied link and no account: preview says `confirm_email`; `POST /api/v1/invitations/send-link/ {token}`
emails a fresh link to the invited address only, so only the mailbox owner can continue.

**Send-link** (public, our design): for a holder of either live link of a pending, unexpired invitation of an active
company, issue a new emailed link (the previous one dies; the copy link, the expiry and the responsible inviter are
unchanged) and email it after commit. Always 202 with the same body and `Cache-Control: no-store`, whether anything
was sent or not (unknown, dead, used, revoked or expired token, suspended company, spent budget). Limits: 5 per hour
per client (`invitation_send_link`) and `INVITATION_LINK_EMAILS_PER_HOUR = 3` emails per invitation per hour (shared
cache). Locks: company, then invitation, like every invitation write; retried on deadlock.

**Email verification (D2).** Accepting through the emailed link sets `email_verified_at` when it is empty (an earlier
verification is kept); the copy link never verifies. Verification is still not a login requirement: an unverified
existing account can accept with the copy link and sign in. The verification UPDATE (`_record_email_verified`) runs
last in the acceptance transaction, after the company and invitation locks. Nothing that locks a user row waits for a
company row (Step 6 creation and password changes lock the user, then only their own rows), so there is no cycle.
PostgreSQL tests overlap it with a password change in both orders.

**Legacy invitations (D4).** Invitations created before `invitations.0002` (NULL emailed digest) behave as copy-link
only: existing accounts can still join; a new invitee uses send-link (or the inviter resends) to get an emailed link.

**Names (D5).** Names given when an invitation creates an account follow the profile rule (`clean_person_name`, both
optional): control characters, line breaks, separators and text-direction overrides are refused with
`invalid_first_name` / `invalid_last_name` (400); surrounding spaces are trimmed. Registration still only truncates
names; it is not changed here.

**Accounts that may have been created through H1 (D7).** No automatic change. An operator can review accounts created
by an invitation acceptance that were never verified (run by hand, read only, on the database concerned):

    SELECT u.id, u.email, u.created_at, i.company_id, i.accepted_at
    FROM invitations_invitation i
    JOIN accounts_companymembership m ON m.id = i.membership_id
    JOIN accounts_user u ON u.id = m.user_id
    WHERE i.state = 'accepted' AND u.email_verified_at IS NULL
      AND u.created_at BETWEEN i.accepted_at - interval '5 minutes' AND i.accepted_at;

A legitimate invitee and a takeover look the same here; the owner can confirm through password reset, which ends every
session of the account.

**Tests.** `apps/invitations/tests/test_ownership.py` covers the H1 regressions: the copy link cannot create an
account (service and API); the emailed token is in no response or log; `next_step`; send-link, its budget, throttle and
silent answers; legacy rows; names; the lookup-then-lock windows. `apps/invitations/tests/pg/test_pg_ownership.py`
covers real overlap: send-link against acceptance in both orders, against resend and revoke, and against itself; two
emailed acceptances; the verification write against a password change in both orders; the unique column; real
deadlocks retried for send-link and emailed acceptance. Stage 9 tests that created accounts with the copy link now use
the emailed link, and `test_verification.py` asserts "the copy link never verifies, the emailed link does" (D2).
Migration tests: 45 migrations, the `invitations.0001 < 0002` order, the accounts.0003 reverse plan, and a
rollback/reapply test of `invitations.0002`.

**Remaining.** Mail is still sent during the request (M2 timing). Send-link adds a small mail-volume surface, bounded
by its two limits, which need the shared cache (Redis) in production.

## Corrections after the final integration audit

* **Public invitation endpoints and the Authorization header.** Preview and send-link no longer authenticate at
  all (`authentication_classes = []`), like the authn public endpoints. Acceptance uses
  `OptionalSessionJWTAuthentication`: a valid access token identifies its user exactly as everywhere else
  (signature, expiry, active account, credentials version); a missing, malformed, expired, revoked or deactivated
  user's token makes the caller ANONYMOUS, never another user. Every acceptance rule is unchanged: an anonymous
  caller still gets `login_required` for an address that has an account, and `email_confirmation_required` for the
  copy link with no account (only the emailed link creates an account). The schema marks acceptance sign-in as
  optional. Tests: `apps/invitations/tests/test_public_auth.py`.
* **Production link URLs.** `config.settings.prod` now requires `INVITATION_ACCEPT_URL`, `PASSWORD_RESET_URL`,
  `EMAIL_VERIFICATION_URL` and `REGISTRATION_COMPLETE_URL`: present, `https`, a real host (not localhost,
  `*.localhost`, loopback, unspecified or link-local addresses), no credentials, no fragment. Otherwise the
  deployment stops at startup with an error that names the setting, never its value. Development and test keep their
  localhost defaults. Tests: `apps/common/tests/test_link_settings.py`.
* **Registration names** follow the profile's name rule (as invitation acceptance does): trimmed, NFC, at most 150
  characters, no control characters, line breaks, separators or text-direction controls; refusals are
  `invalid_first_name` / `invalid_last_name` (400) before anything is created, and the link stays unspent. Names are
  no longer silently truncated.
* **Integration tests.** `apps/authn/tests/test_journey.py` walks one invitee through the whole stage over the API
  (invitation, send-link with the copy token, preview and acceptance with the emailed link, login,
  `/auth/me/workspaces/`, members list, password change, old access and refresh tokens refused).
  `apps/authn/tests/pg/test_pg_workspace_create.py` adds a real row-lock overlap: an emailed acceptance by an
  unverified signed-in account against workspace creation holding that account's row.
