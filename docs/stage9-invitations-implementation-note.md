# Stage 9: Invitations

App: `apps/invitations`. Migration: `invitations.0001_initial` (depends on `accounts.0003`).

## Endpoints
Company-scoped (require active membership holding `team.invites`):
- `GET/POST /api/v1/companies/{company_id}/invitations/` (list pending / create)
- `GET/DELETE /api/v1/companies/{company_id}/invitations/{id}/` (retrieve / revoke)
- `POST /api/v1/companies/{company_id}/invitations/{id}/resend/` (new token, new 48 h, old link dies; the resender takes over, see below)

Public (token is the credential, throttled `invitation_token` 30/min):
- `POST /api/v1/invitations/preview/`
- `POST /api/v1/invitations/accept/` (signed-in JWT user, or anonymous with password for a new account)

## Lifecycle
pending -> accepted | revoked | expired. Token = `secrets.token_urlsafe(32)`; only the SHA-256 digest is stored.
The raw token appears only in the create/resend response (`Cache-Control: no-store`) and the email.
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
Who may resend/cancel others' invitations; re-inviting removed members (refused: `already_member`); seat limits;
no login/token endpoint exists yet, so accepting creates the account but issues no JWT; no separate invitation audit table
(access changes are audited in AccessChangeLog); `invited_by` column on `company_memberships` not added.
