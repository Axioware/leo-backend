# Stage L1b-3 — Lead notes, company tags and timeline integration (implemented, uncommitted)

Status: implemented and tested; not committed; **no migration**; nothing applied to `leo_crm_dev`.
PostgreSQL tests ran on `leo_crm_test` only. Builds on L1a (`1f867bb`), L1b-1 (`40bea4d`) and
L1b-2 (`d113cce`).

Evidence labels: **Spec** (LEO specification documents in `docs/`), **Spec [L]** (recorded there as
observed live), **Inferred**, **Decision** (approved implementation decision, not verified LEO
behaviour), **Unknown**. No live LEO research was possible.

## 1. Files

| File | Change |
|---|---|
| `apps/leads/notes.py` (new) | Note services: `visible_notes`, `add_note`, `update_note`, `delete_note`; `_may_rewrite` (the one author-or-Admin rule) |
| `apps/leads/tags.py` (new) | Catalogue: `company_tags` (usage counts), `create_tag`, `update_tag`; lead tagging: `add_tag`, `remove_tag` |
| `apps/leads/timeline.py` | Notes as a third `UNION ALL` source; `render` of note items |
| `apps/leads/constants.py` | Event kinds `note_added`, `note_edited`, `note_pinned`, `note_unpinned`, `note_deleted`, `tag_added`, `tag_removed` |
| `apps/leads/serializers.py` | `NoteWriteSerializer`, `NoteSerializer`, `TagWriteSerializer`, `TagSerializer`, strict text field; `ActivityItemSerializer.type` gains `note` |
| `apps/leads/views.py`, `urls.py` | `LeadNoteListView`, `LeadNoteDetailView`, `LeadTagView`, `TagListView`, `TagDetailView`; `?tag=` list filter; 409 `tag_name_taken` |
| Tests | `tests/test_notes.py` (31), `tests/test_tags.py` (38), `tests/test_timeline.py` (+6, 12 total), `tests/pg/test_pg_leads_notes_tags.py` (13) |

No model, migration, permission-registry or settings change. `LeadNote`, `Tag` and `LeadTag` and
their company-scoped foreign keys, unique and check constraints come from L1a (`leads.0001`).

## 2. What LEO says (evidence)

| Topic | Evidence | Clone |
|---|---|---|
| Lead tags exist, company-defined | Spec [L] (Settings → Pipelines): "Lead Tags ('Your own labels for deals') … 'Your tags' list with a color per tag, click to rename, usage count ('on N deals'), and 'Add tag'" | Catalogue: list with `usage_count`, create, rename, recolour |
| Tags only label and filter | Spec [L]; Modules map: "Tags only label and filter, though an outgoing webhook can trigger on a tag" | No side effects; webhooks deferred |
| Who defines / applies tags | Modules map: "Configured in: Settings → Pipelines … Admin defines, users or imports fill"; lead record has a "Tag picker" | Catalogue: `settings.pipelines`; tagging: `leads.edit` (**Decision**, matches the outline) |
| Tags filter on the board | Spec [L]: the switch "adds a Tags filter on the board and tagging on every deal" | `?tag=` filter (ANY, **Decision**) |
| The "Use custom tags on leads" switch | Spec [L] | **Not implemented** (needs a stored setting = migration); tagging is always on |
| Tag deletion | Not observed (only rename and add) | **Not implemented** (Unknown) |
| Team notes: mentions, pins, templates; never seen by the seller | Modules map | Notes with pins; mentions / templates / forms deferred |
| A note has "text, mentions, tags"; `note-tags` separate from `lead-tags` | Spec (entity list; API route list) | Note-tags deferred (Unknown behaviour) |
| Who edits / deletes notes; whether Read Only can post | Not documented | **Decision**: `leads.edit` to add / pin; text and delete: author or Admin; Read Only cannot |
| Shared timeline of activity | Modules map: "the shared timeline of texts, calls, voicemails, emails and system events, per deal or person"; Spec route `leads/{id}/feed` | Notes join events and stage history; calls / texts later |
| Whether tag and note changes appear in LEO's feed | Not documented | **Decision**: events are written for every real change |
| Bulk tagging | Bulk-action list (Map) has no tagging | Not implemented |

## 3. Endpoints (under `/api/v1/companies/{company_id}/`)

All JSON-only, `Cache-Control: no-store`, errors `{"detail", "code"}` (validation adds `fields`).
Tenant rules first (non-member 404, suspended company 403). Lead visibility only through
`scope.get_visible_lead` / `scope.visible_leads`: an out-of-scope, deleted or other company's lead is
404 `lead_not_found` on every endpoint.

| Method and path | Permission | Body / response | Errors |
|---|---|---|---|
| `GET leads/{id}/notes/` | `leads.view` | Paginated (25) notes, not deleted, pinned first, then newest (`-pinned, -created_at, -id`). Note: `id, body, pinned, author {membership_id, name} \| null, created_at, updated_at` | 404 |
| `POST leads/{id}/notes/` | `leads.edit` | `{body, pinned?}` → 201 note | 400 `invalid_request` / `unknown_field`, 403, 404 |
| `PATCH leads/{id}/notes/{note_id}/` | `leads.edit`; `body` also needs author or Admin | `{body?, pinned?}` (at least one) → 200 note | 400, 403 `not_authorized` / `not_note_author`, 404 `lead_not_found` / `note_not_found` |
| `DELETE leads/{id}/notes/{note_id}/` | `leads.edit` + author or Admin | 204 (soft delete: `deleted_at`) | 403 `not_note_author`, 404 (again: `note_not_found`) |
| `PUT leads/{id}/tags/{tag_id}/` | `leads.edit` | no body → 200 lead detail | 403, 404 `lead_not_found` / `tag_not_found` |
| `DELETE leads/{id}/tags/{tag_id}/` | `leads.edit` | 200 lead detail | 403, 404 |
| `GET tags/` | any active member | Company tags by name (case-insensitive), not paginated: `id, name, color, usage_count, created_at, updated_at` | — |
| `POST tags/` | `settings.pipelines` | `{name, color?}` → 201 tag | 400, 403, 409 `tag_name_taken` |
| `PATCH tags/{tag_id}/` | `settings.pipelines` | `{name?, color?}` (at least one) → 200 tag | 400, 403, 404 `tag_not_found`, 409 |
| `GET leads/?tag=<id>[&tag=<id>…]` | `leads.view` | Leads carrying ANY of the tags (max 20 values), inside the visible set; other filters and pagination unchanged | 400 `invalid_filter` |

Validation (**Decision** unless stated):
- Note `body`: a JSON string, trimmed, 1–10,000 characters (numbers / booleans refused, NUL refused).
- Tag `name`: a JSON string, trimmed, 1–60 characters (model limit); unique per company ignoring
  case — the database's `Lower(name)` unique index is authoritative. Renaming a tag to a different
  case of its own name is allowed.
- Tag `color`: empty or `#rrggbb` (the clone UI uses a colour picker), stored lower-case.
- `usage_count`: the non-deleted leads carrying the tag **that the requesting member may see**
  (archived leads included). An Admin sees the company total; an own-scope User's count never
  reveals leads outside their scope.

### Permission semantics checked

`settings.pipelines` is a boolean registry permission: default Admin = on, User = off, Read Only =
off; not `read_only_safe`, so it cannot be granted to Read Only; grantable to a User individually
(override). Tests prove: User and Read Only are refused catalogue writes by default; a User granted
`settings.pipelines` may create and rename; a User who can tag leads (`leads.edit`) still cannot
create or rename tags. Services re-check the permission themselves (defence in depth).

## 4. Events (append-only `LeadEvent`, same transaction as the change)

| Kind | `data` |
|---|---|
| `note_added` | `{note, pinned}` |
| `note_edited` | `{note}` |
| `note_pinned` / `note_unpinned` | `{note}` |
| `note_deleted` | `{note}` |
| `tag_added` / `tag_removed` | `{tag}` |

Identifiers and a boolean only: **a note's text is never copied into an event** (tested). One PATCH
that changes text and pin writes two events (`note_edited`, then the pin event). Unchanged values
(same text after trimming, same pin state, tag already on / not on the lead) write nothing.
Catalogue changes write no audit log (approved).

## 5. Versions

- Tag add / remove that changes something increments `Lead.version` without requiring
  `expected_version` (approved): adding or removing one tag cannot overwrite another change, and the
  bump makes a client with a stale copy get `version_conflict` on its next edit (tested).
- Notes never change `Lead.version`.
- Notes have no version: two edits of one note apply in turn and **the last write wins**; each
  writes its own event (approved; tested on PostgreSQL).

## 6. Locking and transactions

- Every note write and every lead-tag change runs in one transaction that first locks the lead row
  through `editing._lock_visible` (`FOR NO KEY UPDATE OF` the lead, no joins — the L1b-1 pattern),
  re-resolving visibility. Note writes then lock the note row (`FOR NO KEY UPDATE`), re-checking
  `deleted_at IS NULL` under the lock. Order everywhere: lead → note. No company-counter lock (no
  phone is written). Member removal / access changes lock company → memberships and never leads or
  notes, so no cycle.
- A note being added while the lead is deleted: whichever takes the lead lock second sees the
  other's result (note refused with `lead_not_found`, or the deletion simply follows the note).
- `LeadTag` rows are written only under their lead's lock, so add/remove are serialised per lead and
  the "already there" check is stable.
- Tag creation: a pre-check, then the insert in a savepoint; a concurrent insert of the same name in
  another case blocks on the unique index and, after the first commits, is reported 409
  `tag_name_taken`. Rename locks the tag row; a rename onto a name being taken concurrently resolves
  the same way.
- Any exception after the first write (including a failing event write) rolls the whole operation
  back (tested for add / edit / pin / delete note and add / remove tag).

## 7. Timeline (`GET leads/{id}/activity/`)

Notes that are not deleted are the third `UNION ALL` source beside `LeadEvent` and
`LeadStageHistory`. Order: `created_at` desc, then record type (`stage_history`, `note`, `event` at
one instant), then id desc — total and stable; 25 per page. A note item: `type "note"`,
`kind "note"`, `source "api"`, `actor` = the author, `data {body, pinned, updated_at}` with the
note's **current** text at its creation time. A note also has its `note_added` event; a deleted note
leaves the timeline while its events stay. Rendering stays a fixed number of queries.

The note-only placeholder columns of the event and history branches are explicitly cast
(`''::text`, `NULL::boolean`, `NULL::timestamptz`): PostgreSQL resolves `A UNION ALL B UNION ALL C`
as `(A ∪ B) ∪ C`, and untyped placeholders in A and B would be typed `text` there and clash with the
notes' boolean / timestamp columns (found by the full PostgreSQL suite; SQLite does not check this).

## 8. Tests

SQLite (in-memory, `--nomigrations`, db guard):
- `test_notes.py` 31, `test_tags.py` 38, `test_timeline.py` 12 (6 new): roles (Admin / User / Read
  Only), author vs another User, out-of-scope and cross-company ids, archived (allowed) and deleted
  (404) leads, suspended company, validation and length limits, case-insensitive uniqueness,
  normalisation, no-ops, versions, events and payload privacy, rollback, usage counts within scope,
  the ANY filter, timeline order / tie-break / pagination, flat query counts.
- All lead tests: 214 passed, 43 skipped (PostgreSQL-only) before the 13th PostgreSQL test was added.
- Full suite (final code): **3,115 passed, 594 skipped**.

PostgreSQL (`leo_crm_test`, 127.0.0.1:5433, PostgreSQL 18.6, OID 16689; preflight OK; 52
migrations, 51 tables; no migration applied, no reset, `--reuse-db`):
- `test_pg_leads_notes_tags.py` 13 tests: concurrent case-insensitive creation; concurrent rename
  onto one name; two adds of one tag; add vs remove; tag change vs lead edit at one version; note vs
  lead deletion (both orders); two edits of one note; edit vs note deletion; database refusal of
  cross-company notes / lead tags, duplicate links, case duplicates, untrimmed names, empty bodies;
  the three-source timeline query on PostgreSQL.
- History, reported as it happened:
  1. First run of the new file: 11 passed, 1 failed — a defect in the new test (its waiting worker
     was a User without a seat, correctly refused `lead_not_found`); changed to a second Admin.
     Then 10 consecutive clean runs (12 passed each).
  2. First full PostgreSQL suite: 592 passed, **1 failed** — L1b-1's
     `test_the_activity_timeline_union_runs_on_postgresql`: `UNION types text and boolean cannot be
     matched`, a real defect in the new timeline union (section 7). Fixed with explicit casts;
     L1b-1's PostgreSQL editing file then 8/8; a 13th test (timeline with notes on PostgreSQL) was
     added; the new file then ran 10 consecutive clean times (13 passed each).
- Full PostgreSQL suite after the fix: see section 10.

Static: `manage.py check` clean; `makemigrations --check --dry-run` no changes; `spectacular
--validate --fail-on-warn` clean; `pip check` clean; `git diff --check` clean.

## 9. Not implemented / remaining parity questions

Deferred: mentions and notifications, note templates and forms, note-tags, tag deletion /
archiving, the "Use custom tags on leads" switch, tag webhooks, bulk tagging, note audience /
"handled" state (clone UI only), accepting tags at lead creation, member names for seat events in
the timeline.

Open LEO questions:
1. Who may edit / delete a note (author, Admin, managers?) and whether notes keep an edit history.
2. Whether Read Only members may post notes.
3. Whether tags can be deleted, and what happens to leads carrying a deleted tag.
4. Whether LEO's feed shows tag and note changes as entries.
5. Whether multiple board tag filters mean ANY or ALL.
6. How note-tags behave and who manages them.
7. Whether the usage count in Settings is company-wide for non-Admins granted the page (the clone
   counts within the member's lead scope).
8. Whether "admins only" in "Stage history, and ad click data (admins only)" covers stage history.

## 10. Full PostgreSQL suite

After the fix: **594 passed, 0 failed, 0 skipped** (3,115 SQLite-only tests deselected), no
deadlocks or errors. Connections only to `leo_crm_test:5433` (plus the server's `postgres`
maintenance database on 5433 for the existence check); never port 5432 or `leo_crm_dev`. Identity
after the run unchanged: `leo_crm_test`, 18.6, OID 16689, 52 migrations, 51 tables, no other
backends.
