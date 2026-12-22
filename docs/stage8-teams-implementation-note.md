# Stage 8 (Teams): implementation note

Source: *LEO CRM Teams reverse-engineering report for Stage 8*. "LEO unknown" means the report
could not establish LEO's behavior.

## What a team is here

A name and a list of company members. It grants no permission, visibility, ownership or ringing.
Code: `apps/teams`. API: `/api/v1/companies/{company_id}/teams/`.

## Choices made where LEO is unknown

| Topic | What we do |
|---|---|
| Duplicate team names | Allowed. |
| People per team, teams per company | No limit. "20 per team" comes only from LEO Chat. |
| Team name length | 100 characters (our limit). |
| Who may see teams | Every Teams endpoint, reads included, needs `team.teams`. Board and report filters will later need a names-only read for other members. |
| Pending invitees | Cannot be added: only active members can. |
| Reactivated members | Removal from the company drops team links; reactivation does not restore them. |
| Audit | `TeamChangeLog` (append-only) records who changed what. It has no API and is not used for reports. |

## Permissions

`team.teams` is the existing permission. Admins hold it; a User needs a grant; Read Only never holds
it; job roles never count. Only an Admin (or the system or a platform operator) can grant it
(`admin_grant_only` in the registry). A non-Admin manager can still deny or clear it.

## Not in this stage

* Lead distribution, Teams Round Robin, rotation state, availability. Teams have no order or weight;
  the distribution stage should keep those in its own tables, referencing `teams.Team`.
* The "Remove member" wizard (handover of deals, phone line and reports). Only the existing status
  change to *removed* exists; it now also drops team links.
* Leads and deals do not exist yet, so "deleting a team changes no lead or deal" cannot be tested.
  No team column should be added to them as an owner.
* A Django admin screen for teams.

## Open items for later decisions

* LEO says only an Admin grants any Team page. Resolved in Stage 11.0: `team.invites`,
  `team.lead_distribution` and `team.default_seats` now carry `admin_grant_only` like
  `team.teams` (see `stage11-0-foundations-implementation-note.md`). Who may open the Team page
  itself is still open.
* Stage 11.0 also excludes switched-off accounts (`User.is_active` false) from the unassigned
  list and refuses them in `create_team` and `add_member` (`member_not_active`).
* Teams Round Robin questions in section 12 of the report (rep on two teams, whole team away,
  absence and owed turns) must be answered before the distribution stage.
* The pending-member grant gap found while testing Stage 8 is fixed in Stage 8.1; see
  `stage8.1-pending-member-grant-fix.md`.

## Deployment

Run `manage.py migrate` (adds `teams.0001_initial`) before serving this code: removing a member now
reads the team tables. No `sync_permissions` run is needed for this stage.
