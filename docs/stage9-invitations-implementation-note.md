# Stage 9: Invitations

App: `apps/invitations`. Migrations: `invitations.0001_initial` (depends on `accounts.0003`) and
`invitations.0002_invitation_email_token_digest` (Stage 10 Step 8, the emailed link; see "Two links" below).

## Endpoints
Company-scoped (require active membership holding `team.invites`):
- `GET/POST /api/v1/companies/{company_id}/invitations/` (list pending / create)
- `GET/DELETE /api/v1/companies/{company_id}/invitations/{id}/` (retrieve / revoke)
- `POST /api/v1/companies/{company_id}/invitations/{id}/resend/` (new copy and emailed links, new 48 h, both old links die; the resender takes over, see below)

Public (token is the credential, throttled `invitation_token` 30/min):
- `POST /api/v1/invitations/preview/`
- `POST /api/v1/invitations/accept/` (signed-in JWT user with either link, or anonymous with a password for a new
  account, which needs the emailed link). Sign-in is optional here: a missing or invalid token makes the caller
  anonymous. Preview and send-link ignore the Authorization header entirely.
- `POST /api/v1/invitations/send-link/` (Stage 10 Step 8; throttled `invitation_send_link` 5/hour per client and 3
  emails per invitation per hour; always 202 with the same body)

## Lifecycle
pending -> accepted | revoked | expired. Tokens = `secrets.token_urlsafe(32)`; only SHA-256 digests are stored.

**Two links (Stage 10 Step 8, the H1 fix).** Each invitation has a COPY link (`token_digest`), whose raw token appears
only in the create/resend response (`Cache-Control: no-store`) for the inviter to copy, and an EMAILED link
(`email_token_digest`), whose raw token appears only in the email to the invited address and never in any response or
log. Only the emailed link can create the invitee's account (proof of the mailbox), and accepting through it records
the email as verified. The copy link lets the owner of an existing account (signed in, same email) join, and nothing
else: without an account it answers 403 `email_confirmation_required`. Preview returns `next_step`
(`sign_in` | `create_account` | `confirm_email`). Send-link emails a fresh emailed link to the invited address (never
elsewhere) for a holder of either live link; the previous emailed link dies, the copy link and the expiry stay.
Invitations created before `invitations.0002` have no emailed link (NULL) and behave as copy-link only until a resend
or send-link emails one. Names given on acceptance follow the profile's name rule (control characters, line breaks
and text-direction overrides refused: `invalid_first_name` / `invalid_last_name`).
Creation rehearses the access level/permissions through the real access services in a rolled-back savepoint.
Resend: the resender's own authority is rehearsed against the stored level and permissions through the access
services (same rules as creation). If it holds, the resender becomes `invited_by`, the inviter whose authority is
re-checked at acceptance; if not, nothing changes (old link, inviter and state stay). A resender who could not have sent the
invitation therefore cannot obtain a working link for it. Revoke needs only `team.invites`.
Acceptance (company lock first): creates a pending membership via `record_membership_created`, applies level and
overrides as the inviter via the access services, assigns job roles, then `set_membership_status(active)`, which runs the
Stage 8.1 first-activation replay. If the responsible inviter has lost authority the acceptance fails (`inviter_not_authorized`); any
authorized member can recover the invitation by resending it, which makes them the responsible inviter.

## Open LEO questions
Who may resend/cancel others' invitations (still open in general; only the Stage 11.3 member-removal flow now revokes or
takes over the removed member's pending invitations, our own choice: see `stage11-3-member-removal-implementation-note.md`);
re-inviting removed members (refused: `already_member`); seat limits;
accepting creates the account but returns no tokens: the new member then signs in through `POST /api/v1/auth/login/`
(Stage 10 Step 3) (whether LEO signs the invitee in directly is unknown); no separate invitation audit table
(access changes are audited in AccessChangeLog); `invited_by` column on `company_memberships` not added.
