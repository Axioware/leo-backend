"""
Stage L1b-3: team notes on a lead (``LeadNote``): list, add, edit the text, pin / unpin, soft delete.

LEO (Map, Team notes): "Notes with mentions, pins and note templates. Never seen by the seller."
Pins are implemented here; mentions, templates, note forms and note-tags are later phases.

Policy (approved implementation decisions, NOT verified LEO behaviour):
  - adding a note, pinning / unpinning: ``leads.edit`` (so Read Only members cannot);
  - changing the text or deleting: ``leads.edit`` AND (the note's author OR an Admin);
  - the body is trimmed, 1 to 10,000 characters;
  - archived leads accept notes; deleted / out-of-scope / other company's leads are
    ``lead_not_found``; a deleted or unknown note (or another lead's) is ``note_not_found``.

Locking: every write runs in one transaction that first locks the LEAD row (``editing._lock_visible``:
the visibility rule, no joins), then the NOTE row. Lead before note everywhere, so a note write
and a lead deletion are serialised (a note is never added to a lead deleted meanwhile), and two
writes to one note are serialised. Notes carry no version: two edits of the same note apply in
turn and the last one wins; each successful change writes its own event. Notes never change the
lead's ``version`` (they are not part of the lead card a stale ``expected_version`` protects).

Admin re-check (L1b-3.1): changing the text of, or deleting, ANOTHER member's note rests on the
actor being an Admin. That is re-checked under lock: after the lead and note locks, the company row
is locked FOR SHARE and the actor's membership is re-read (same company, active, active account,
still Admin), so a demotion or removal committed before it — or waiting on it — is honoured
(``not_note_author``). Access-level changes and member removal lock the company row FOR NO KEY
UPDATE first and never lock leads or notes, so the order lead -> note -> company forms no cycle
(the same order as L1b-2 seat changes: lead -> company). The author path and pinning keep the
request-time check (as L1b-1 lead edits do) and take no company lock.

Events (append-only ``LeadEvent``; identifiers only, never the note text):
  note_added {note, pinned}, note_edited {note}, note_pinned {note}, note_unpinned {note}, note_deleted {note}
"""

from django.db import transaction
from django.utils import timezone

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.registry import ADMIN
from apps.accounts.models import Company, CompanyMembership
from apps.common.retry import retry_on_deadlock

from . import constants as c
from . import scope
from .seats import _share_lock
from .editing import EDIT, _event, _lock_visible
from .models import LeadNote

MAX_BODY = 10_000


def visible_notes(company_id, membership_id, lead_scope, lead_id):
    """The lead's notes that are not deleted, pinned first, newest first (lead visibility enforced)."""
    lead = scope.get_visible_lead(company_id, membership_id, lead_scope, lead_id)
    return (
        LeadNote.objects.filter(company_id=company_id, lead=lead, deleted_at__isnull=True)
        .select_related("author__user")
        .order_by("-pinned", "-created_at", "-id")
    )


def _require_edit(effective):
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change notes on this lead.")


def _still_admin(company_id, membership_id):
    """Under the lead and note locks: company row FOR SHARE, then the actor re-read from the database."""
    _share_lock(Company, company_id)
    return CompanyMembership.objects.filter(
        pk=membership_id, company_id=company_id, status=CompanyMembership.Status.ACTIVE,
        user__is_active=True, access_level=ADMIN,
    ).exists()


def _may_rewrite(actor, effective, note, company_id):
    """
    The one rule for changing a note's text or deleting it: its author, or an Admin. Call it with
    the lead and note locked. The author path takes no further lock; the Admin path is re-checked
    under the company lock (a stale request-time Admin is refused).
    """
    if note.author_id is not None and note.author_id == actor.membership_id:
        return True
    if effective.access_level != ADMIN:
        return False
    return _still_admin(company_id, actor.membership_id)


def _locked_note(actor, company_id, effective, lead_id, note_id):
    lead = _lock_visible(actor, company_id, effective, lead_id)
    note = (
        LeadNote.objects.select_for_update(no_key=True)
        .filter(company_id=company_id, lead=lead, pk=note_id, deleted_at__isnull=True)
        .first()
    )
    if note is None:
        raise AccessValidationError("note_not_found", "No such note.")
    return lead, note


@retry_on_deadlock
def add_note(actor, company_id, effective, lead_id, body, pinned=False):
    _require_edit(effective)
    with transaction.atomic():
        lead = _lock_visible(actor, company_id, effective, lead_id)
        note = LeadNote.objects.create(
            company_id=company_id, lead=lead, author_id=actor.membership_id, body=body, pinned=pinned,
        )
        _event(lead, actor, c.NOTE_ADDED, note=str(note.pk), pinned=pinned)
        return note


@retry_on_deadlock
def update_note(actor, company_id, effective, lead_id, note_id, changes):
    """
    ``changes``: any of ``body`` and ``pinned``. Sending ``body`` needs authorship or Admin even if
    the text is unchanged. Unchanged values write nothing; each real change writes one event.
    """
    _require_edit(effective)
    with transaction.atomic():
        lead, note = _locked_note(actor, company_id, effective, lead_id, note_id)
        if "body" in changes and not _may_rewrite(actor, effective, note, company_id):
            raise AccessDenied("not_note_author", "Only the note's author or an Admin can change its text.")
        kinds, fields = [], []
        if "body" in changes and changes["body"] != note.body:
            note.body = changes["body"]
            fields.append("body")
            kinds.append(c.NOTE_EDITED)
        if "pinned" in changes and changes["pinned"] != note.pinned:
            note.pinned = changes["pinned"]
            fields.append("pinned")
            kinds.append(c.NOTE_PINNED if note.pinned else c.NOTE_UNPINNED)
        if not fields:
            return note
        note.save(update_fields=[*fields, "updated_at"])
        for kind in kinds:
            _event(lead, actor, kind, note=str(note.pk))
        return note


@retry_on_deadlock
def delete_note(actor, company_id, effective, lead_id, note_id):
    """Soft delete (``deleted_at``): the note leaves the note list and the timeline; the row stays."""
    _require_edit(effective)
    with transaction.atomic():
        lead, note = _locked_note(actor, company_id, effective, lead_id, note_id)
        if not _may_rewrite(actor, effective, note, company_id):
            raise AccessDenied("not_note_author", "Only the note's author or an Admin can delete it.")
        note.deleted_at = timezone.now()
        note.save(update_fields=["deleted_at", "updated_at"])
        _event(lead, actor, c.NOTE_DELETED, note=str(note.pk))
