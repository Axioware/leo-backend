"""
Stages L1b-1 and L1b-2: changing a lead: edit, stage move, archive / unarchive, soft delete, and
assigning / replacing / clearing a seat (L1b-2, at the end).

Every mutation runs ``_locked``: inside one transaction it checks the permission, finds the lead
through ``scope.get_visible_lead`` (the one visibility rule; out of scope, deleted or another
company's = ``lead_not_found``) while LOCKING its row (``FOR NO KEY UPDATE OF`` the lead only), and
only then compares ``expected_version``: a stale version is 409 ``version_conflict``. A change that
changes something increments ``version`` and writes an append-only ``LeadEvent`` (and, for a move,
a ``LeadStageHistory`` row) in the same transaction; a no-op writes nothing and keeps the version.
Any refusal raises before the first write, and anything raised later rolls the whole transaction
back.

Lock order: these operations write no phone number, so they take no ``LeadCounter`` lock. A future
operation that writes a phone must take the counter lock BEFORE the lead lock (L1a's order).

Creator attribution (``created_by``) and the own-scope policy are never touched here.
"""

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock
from apps.pipelines.models import Stage
from apps.pipelines.services import visible_boards

from . import constants as c
from . import gates, scope, seats
from .models import Lead, LeadEvent, LeadSeat, LeadStageHistory

EDIT, DELETE = "leads.edit", "leads.delete"
EDITABLE_FIELDS = ("temperature", *c.MONEY_FIELDS, "vendor", "source")


class VersionConflict(AccessValidationError):
    def __init__(self, current):
        super().__init__("version_conflict", "The lead was changed by someone else. Reload it and try again.")
        self.current = current


@dataclass(frozen=True)
class Result:
    lead: Lead
    changed: bool


def _lock_visible(actor, company_id, effective, lead_id):
    return scope.get_visible_lead(
        company_id, actor.membership_id, scope.scope_of(effective), lead_id,
        # The lead row alone, with no joins: under READ COMMITTED a waiter re-checks the row after the
        # holder commits, and a join to board / stage would be re-checked against the OLD stage row,
        # turning a lead moved meanwhile into lead_not_found instead of version_conflict.
        prepare=lambda leads: leads.select_for_update(no_key=True, of=("self",)),
    )


def _locked(actor, company_id, effective, lead_id, expected_version, permission):
    if not effective.allows(permission):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    lead = _lock_visible(actor, company_id, effective, lead_id)
    if lead.version != expected_version:
        raise VersionConflict(lead.version)
    return lead


def _event(lead, actor, kind, **data):
    event = LeadEvent(company_id=lead.company_id, lead=lead, kind=kind, data=data)
    event.set_actor(actor)
    event.save()


def _save(lead, fields):
    lead.version += 1
    lead.save(update_fields=[*fields, "version", "updated_at"])


def _text(value):
    if value is None:
        return None
    return str(getattr(value, "pk", value))


# --- edit -----------------------------------------------------------------------------------


@retry_on_deadlock
def update_lead(actor, company_id, effective, lead_id, expected_version, changes):
    """
    Apply ``changes`` ({field: value} with fields from EDITABLE_FIELDS; vendor and source are rows
    of the company, already scoped by the caller). The channel follows the vendor.
    """
    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise AccessValidationError("unknown_field", f"Not editable: {', '.join(sorted(unknown))}.")
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        vendor = changes["vendor"] if "vendor" in changes else lead.vendor
        source = changes["source"] if "source" in changes else lead.source
        if "vendor" in changes and vendor is not None and vendor.pk != lead.vendor_id and not vendor.is_active:
            raise AccessValidationError("vendor_inactive", "This vendor is deactivated.")
        if "source" in changes and source is not None and source.pk != lead.source_id and not source.is_active:
            raise AccessValidationError("source_inactive", "This source is deactivated.")
        if ("vendor" in changes or "source" in changes) and source is not None and (
            vendor is None or source.vendor_id != vendor.pk
        ):
            raise AccessValidationError("source_vendor_mismatch", "The source must belong to the lead's vendor.")

        wanted = {name: value for name, value in changes.items() if name not in ("vendor", "source")}
        if "vendor" in changes or "source" in changes:
            wanted["vendor"], wanted["source"] = vendor, source
        if "vendor" in changes and getattr(vendor, "pk", None) != lead.vendor_id:
            # The channel is the vendor's when the vendor is chosen; it is not re-derived on other
            # edits (a vendor can later change channel in LEO; whether reports follow is unverified).
            wanted["channel_id"] = vendor.channel_id if vendor is not None else None
        diff, fields = {}, []
        for name, value in wanted.items():
            column = name if name.endswith("_id") else f"{name}_id" if name in ("vendor", "source") else name
            old = getattr(lead, column)
            new = getattr(value, "pk", value)
            if old != new:
                label = "channel" if name == "channel_id" else name
                diff[label] = {"old": _text(old), "new": _text(new)}
                setattr(lead, column, new)
                fields.append(column)
        if not diff:
            return Result(lead, False)
        _save(lead, fields)
        _event(lead, actor, c.LEAD_UPDATED, changes=diff)
        return Result(lead, True)


# --- move -----------------------------------------------------------------------------------


@retry_on_deadlock
def move_lead(actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason=""):
    """Move the lead to ``stage_id`` on ``board_id``; refused moves raise before any write."""
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        if not visible_boards(company_id, effective).filter(pk=board_id).exists():
            raise AccessValidationError("board_not_found", "No such board.")
        target = Stage.objects.select_related("board").filter(company_id=company_id, pk=stage_id).first()
        if target is None:
            raise AccessValidationError("stage_not_found", "No such stage.")
        if target.board_id != board_id:
            raise AccessValidationError("stage_not_on_board", "The stage is not on that board.")
        if target.pk == lead.stage_id:
            return Result(lead, False)
        if not (target.is_active and target.board.is_active):
            raise AccessValidationError("stage_inactive", "That board or stage is deactivated.")
        gates.check(lead.board, lead.stage, target.board, target)

        from_board, from_stage = lead.board, lead.stage
        history = LeadStageHistory(
            company_id=company_id, lead=lead, board=target.board, from_stage=from_stage, to_stage=target, reason=reason,
        )
        history.set_actor(actor)
        history.save()
        lead.board, lead.stage, lead.stage_entered_at = target.board, target, timezone.now()
        _save(lead, ["board", "stage", "stage_entered_at"])
        _event(
            lead, actor, c.STAGE_CHANGED, history=str(history.pk),
            from_board=str(from_board.pk), from_stage=str(from_stage.pk),
            to_board=str(target.board_id), to_stage=str(target.pk), reason=reason,
        )
        return Result(lead, True)


# --- archive, unarchive, delete -------------------------------------------------------------


def _set_archived(actor, company_id, effective, lead_id, expected_version, archived):
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        if (lead.archived_at is not None) == archived:
            return Result(lead, False)  # already in that state: a no-op, documented
        lead.archived_at = timezone.now() if archived else None
        _save(lead, ["archived_at"])
        _event(lead, actor, c.LEAD_ARCHIVED if archived else c.LEAD_UNARCHIVED)
        return Result(lead, True)


@retry_on_deadlock
def archive_lead(actor, company_id, effective, lead_id, expected_version):
    return _set_archived(actor, company_id, effective, lead_id, expected_version, True)


@retry_on_deadlock
def unarchive_lead(actor, company_id, effective, lead_id, expected_version):
    return _set_archived(actor, company_id, effective, lead_id, expected_version, False)


@retry_on_deadlock
def delete_lead(actor, company_id, effective, lead_id, expected_version):
    """
    Soft delete (an implementation decision; LEO's behaviour is unverified): sets ``deleted_at``,
    keeps every row of the lead, and records ``lead_deleted``. The lead then disappears from every
    lead path (``scope``). There is no restore in L1b-1.
    """
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, DELETE)
        lead.deleted_at = timezone.now()
        _save(lead, ["deleted_at"])
        _event(lead, actor, c.LEAD_DELETED)
        return Result(lead, True)


# --- seats (L1b-2) --------------------------------------------------------------------------


def _seat_locked(actor, company_id, effective, lead_id, expected_version, role, context):
    """
    The security-sensitive order for a seat change, inside the caller's transaction:

      1. resolve the lead through ``scope`` (invisible / deleted / other company: lead_not_found);
      2. ``seats.authorize``: the policy (Admins only, for now); a refused actor never reaches the
         version comparison, so it cannot learn the current version;
      3. lock the lead row (no joins), re-resolving it through ``scope``;
      4. ``seats.reauthorize``: company row FOR SHARE, actor re-read (demoted / removed meanwhile);
      5. compare ``expected_version``.

    The holder is validated and locked by the caller afterwards (step 6).
    """
    lead = scope.get_visible_lead(company_id, actor.membership_id, scope.scope_of(effective), lead_id)
    seats.authorize(actor.membership_id, effective, role=role, context=context, lead=lead)
    lead = _lock_visible(actor, company_id, effective, lead_id)
    seats.reauthorize(company_id, actor.membership_id, role=role, context=context)
    if lead.version != expected_version:
        raise VersionConflict(lead.version)
    return lead


@retry_on_deadlock
def assign_seat(actor, company_id, effective, lead_id, expected_version, role, membership_id):
    """Put ``membership_id`` in the lead's ``role`` seat (assign or replace). Same holder: no-op."""
    with transaction.atomic():
        lead = _seat_locked(actor, company_id, effective, lead_id, expected_version, role, seats.ASSIGN)
        holder = seats.seat_holder(company_id, membership_id, lock=True)
        # Seat rows are only written under their lead's lock, so this read is stable.
        seat = LeadSeat.objects.filter(lead=lead, role=role).first()
        if seat is not None and seat.membership_id == holder.pk:
            return Result(lead, False)
        previous = seat.membership_id if seat is not None else None
        if seat is None:
            LeadSeat.objects.create(company_id=company_id, lead=lead, role=role, membership=holder)
        else:
            seat.membership, seat.assigned_at = holder, timezone.now()
            seat.save(update_fields=["membership", "assigned_at"])
        _save(lead, [])
        _event(lead, actor, c.SEAT_ASSIGNED, role=role, membership=str(holder.pk), previous=_text(previous))
        return Result(lead, True)


@retry_on_deadlock
def clear_seat(actor, company_id, effective, lead_id, expected_version, role):
    """Empty the lead's ``role`` seat. Already empty: no-op."""
    with transaction.atomic():
        lead = _seat_locked(actor, company_id, effective, lead_id, expected_version, role, seats.CLEAR)
        seat = LeadSeat.objects.filter(lead=lead, role=role).first()
        if seat is None:
            return Result(lead, False)
        previous = seat.membership_id
        seat.delete()
        _save(lead, [])
        _event(lead, actor, c.SEAT_CLEARED, role=role, previous=str(previous))
        return Result(lead, True)
