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

GATED MOVES (D2.2c-2 Phase 2). A move that carries a ``form`` is a gated submission and takes the
design's company-first order (design section 8), in one transaction:

  1. ``leads.edit`` from the request's effective permissions (no lock);
  2. the company row ``FOR SHARE``: a suspended company is refused (``company_suspended``); the
     acting membership is re-read (active, active account) and ``leads.edit`` re-resolved from the
     database, so a demotion, override removal or removal committed first is honoured
     (``not_authorized``). Every membership, access, override and option writer locks this row
     ``FOR NO KEY UPDATE`` first, so none of these facts can change until commit;
  3. with a ``request_id``: the advisory lock on (company, request id), then the replay lookup
     (``move_gates``): the same lead, actor and fingerprint REPLAYS (no write; ``Result.replayed``),
     anything else is ``request_id_conflict``;
  4. the lead row ``FOR NO KEY UPDATE OF`` the lead (``_lock_visible``), then ``expected_version``;
  5. reads: target board and stage, the server's gate, the form's claim, the options;
  6. validation: every refusal happens by the end of this step;
  7. writes: ``LeadNote`` (if any), ``LeadStageHistory``, ``LeadGateRecord``, the ``Lead`` (last of
     the rows), then the ``LeadEvent`` rows (``stage_changed``, plus ``note_added`` for a note).

A failure anywhere rolls the whole transaction back: no note, history, record or event survives and
the lead's board, stage and version are unchanged. Moves WITHOUT a form keep the lead-only lock
above; a supported gate reached without its form is ``move_form_required``.

THE UNDER CONTRACT HAND-OFF (D2.2c-3 H3) is a gated move through ``gates.UNDER_CONTRACT`` (a Sales
board into the Under Contract board) and runs in the same transaction and lock order. Step 5 adds
``seats.authorize(HANDOFF)`` per seat (``leads.edit``, already re-read under the company lock in step
2; the hand-off is never Admin-only and never reaches the ordinary seat contexts). Step 6 validates
the deal type, figures, dates and holders (``move_gates``; the holders' membership rows are locked
``FOR SHARE``, after the lead: lead -> memberships, the ordinary seat order). Then:

  7. state checks under the lead lock (Deal and LeadSeat rows are only written under it):
     an open Deal -> ``deal_already_open``; any cancelled or closed Deal -> ``recontract_not_supported``;
     a Dispo / TC seat held by a different member -> ``seat_already_held`` (same member: kept; an
     omitted optional Dispo leaves the seat as it is). All 409;
  8. writes: the ``Deal`` (open, opened_by the actor; D2.3b-1: ``under_contract_on`` = the company's
     local date of the opening, read with the company row in step 2), the empty Dispo / TC seats, the note, then
     ``LeadStageHistory`` -> ``LeadGateRecord`` (with the history and the Deal) -> the Lead (one version
     increment) -> ``stage_changed`` -> one ``seat_assigned`` per filled seat -> ``note_added``.

A CANCELLED move (``gates.CANCELLED``) cancels the lead's open Deal, if any, in the same transaction
(status ``cancelled``, ``cancelled_at``, version + 1; never deleted), before the history; the Dispo
and TC seats are kept. ``stage_changed`` then carries ``cancelled_deal``. Re-contracting a lead with a
cancelled or closed Deal is not supported ([OWNER]).
"""

from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.access import resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.accounts.models import Company, CompanyMembership
from apps.common.retry import _caller_owns_transaction, retry_on_deadlock
from apps.deals.models import Deal
from apps.pipelines.models import Stage
from apps.pipelines.services import visible_boards

from . import constants as c
from . import gates, move_gates, scope, seats
from .models import Lead, LeadEvent, LeadGateRecord, LeadNote, LeadSeat, LeadStageHistory

EDIT, DELETE = "leads.edit", "leads.delete"
EDITABLE_FIELDS = ("temperature", *c.MONEY_FIELDS, "offer_pct", "vendor", "source")  # D2.3b-1: + offer_pct


class SeatAlreadyHeld(AccessValidationError):
    """D2.2c-3 H3: a hand-off chose a different member for a Dispo / TC seat that is already held (409)."""

    def __init__(self, fields):
        super().__init__("seat_already_held", "A chosen seat already has a different holder.")
        self.fields = {name: [{"code": "seat_already_held"}] for name in sorted(fields)}


class VersionConflict(AccessValidationError):
    def __init__(self, current):
        super().__init__("version_conflict", "The lead was changed by someone else. Reload it and try again.")
        self.current = current


@dataclass(frozen=True)
class Result:
    lead: Lead
    changed: bool
    replayed: bool = False  # a gated submission answered from its earlier success (nothing written)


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


def _target(company_id, effective, board_id, stage_id):
    """The destination stage (with its board), or board_not_found / stage_not_found / stage_not_on_board."""
    if not visible_boards(company_id, effective).filter(pk=board_id).exists():
        raise AccessValidationError("board_not_found", "No such board.")
    target = Stage.objects.select_related("board").filter(company_id=company_id, pk=stage_id).first()
    if target is None:
        raise AccessValidationError("stage_not_found", "No such stage.")
    if target.board_id != board_id:
        raise AccessValidationError("stage_not_on_board", "The stage is not on that board.")
    return target


def _require_active(target):
    if not (target.is_active and target.board.is_active):
        raise AccessValidationError("stage_inactive", "That board or stage is deactivated.")


def _write_move(actor, company_id, lead, target, reason, after_history=None):
    """History, then (``after_history``) the gate record, then the lead, then ``stage_changed``."""
    from_board, from_stage = lead.board, lead.stage
    history = LeadStageHistory(
        company_id=company_id, lead=lead, board=target.board, from_stage=from_stage, to_stage=target, reason=reason,
    )
    history.set_actor(actor)
    history.save()
    extra = after_history(history) if after_history is not None else {}
    lead.board, lead.stage, lead.stage_entered_at = target.board, target, timezone.now()
    _save(lead, ["board", "stage", "stage_entered_at"])
    _event(
        lead, actor, c.STAGE_CHANGED, history=str(history.pk),
        from_board=str(from_board.pk), from_stage=str(from_stage.pk),
        to_board=str(target.board_id), to_stage=str(target.pk), reason=reason, **extra,
    )


def move_lead(actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason="", *,
              form=None, request_id=None):
    """
    Move the lead to ``stage_id`` on ``board_id``; refused moves raise before any write. With a
    ``form`` (a dict) it is a gated submission (module notes); ``request_id`` needs a form.
    """
    if form is None:
        if request_id is not None:
            raise AccessValidationError("invalid_request", "Send request_id only with a form.")
        return _plain_move(actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason)
    args = (actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason, form, request_id)
    owned = _caller_owns_transaction()
    try:
        return _gated_move(*args)
    except IntegrityError as exc:
        # Two submissions with one request id raced past the advisory lock (it was bypassed): the
        # unique index refused the second, whose transaction is rolled back. Run it once more: it
        # now finds the first one's record and replays or conflicts. Only the transaction's owner
        # can do that.
        if request_id is None or owned or not move_gates.is_request_race(exc):
            raise
    return _gated_move(*args)


@retry_on_deadlock
def _plain_move(actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason):
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        target = _target(company_id, effective, board_id, stage_id)
        if target.pk == lead.stage_id:
            return Result(lead, False)
        _require_active(target)
        gates.check(lead.board, lead.stage, target.board, target)
        _write_move(actor, company_id, lead, target, reason)
        return Result(lead, True)


def _company_for_share(company_id):
    """
    The company's ``(status, timezone)``, read with its row locked ``FOR SHARE`` (PostgreSQL; SQLite
    has no row locks), or ``(None, None)``. One query: the timezone gives the hand-off's business
    date (D2.3b-1) without another read.
    """
    if connection.vendor != "postgresql":
        row = Company.objects.filter(pk=company_id).values_list("status", "timezone").first()
        return row if row else (None, None)
    table = connection.ops.quote_name(Company._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT status, timezone FROM {table} WHERE id = %s FOR SHARE", [company_id])
        row = cursor.fetchone()
    return tuple(row) if row else (None, None)


def _reauthorize_gated(actor, company_id):
    """
    Step 2 (module notes): the company row FOR SHARE, then the actor's leads.edit from the database.
    Returns ``(effective, company_timezone)``.
    """
    status, company_timezone = _company_for_share(company_id)
    if status == Company.Status.SUSPENDED:
        raise AccessDenied("company_suspended", "This company is suspended.")
    membership = (
        CompanyMembership.objects.filter(
            pk=actor.membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).first()
        if status is not None and actor.membership_id is not None else None
    )
    fresh = resolver.get_effective(membership) if membership is not None else None
    if fresh is None or not fresh.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    return fresh, company_timezone


def business_date(company_timezone, instant):
    """``instant``'s calendar date in the company's timezone (UTC when unknown or invalid)."""
    try:
        zone = ZoneInfo(company_timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return instant.astimezone(zone).date()


@retry_on_deadlock
def _gated_move(actor, company_id, effective, lead_id, expected_version, board_id, stage_id, reason, form, request_id):
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    if reason:
        raise AccessValidationError("reason_not_allowed", "Leave reason empty when sending a form.")
    fingerprint = move_gates.fingerprint(lead_id, board_id, stage_id, form)
    with transaction.atomic():
        effective, company_timezone = _reauthorize_gated(actor, company_id)
        if request_id is not None:
            move_gates.lock_request(company_id, request_id)
            earlier = LeadGateRecord.objects.filter(company_id=company_id, request_id=request_id).first()
            if earlier is not None:
                if not move_gates.same_request(earlier, lead_id, actor, fingerprint):
                    raise AccessValidationError("request_id_conflict", "This request id was already used for another request.")
                # A replay writes nothing. The lead must still be visible to the actor now.
                lead = scope.get_visible_lead(company_id, actor.membership_id, scope.scope_of(effective), lead_id)
                return Result(lead, False, replayed=True)

        lead = _lock_visible(actor, company_id, effective, lead_id)
        if lead.version != expected_version:
            raise VersionConflict(lead.version)
        target = _target(company_id, effective, board_id, stage_id)
        if target.pk == lead.stage_id:
            raise gates.MoveBlocked("gate_mismatch", "This move needs no form.", None)
        _require_active(target)
        gates.refuse_automation_only(target)  # before the gate: a Cold form does not get a lead in
        gate = gates.gate_for(lead.board, lead.stage, target.board, target)
        if gate is None:
            raise gates.MoveBlocked("gate_mismatch", "This move needs no form.", None)
        gates.refuse_unsupported(gate)
        move_gates.check_claim(form, gate)
        handoff = gate is gates.UNDER_CONTRACT
        if handoff:
            for role in move_gates.HANDOFF_SEAT_FIELDS.values():
                seats.authorize(actor.membership_id, effective, role=role, context=seats.HANDOFF, lead=lead)
        submission = move_gates.validate(company_id, gate, form)
        new_seats = _handoff_state(lead, submission) if handoff else {}
        open_deal = _open_deal(lead) if gate is gates.CANCELLED else None

        # Every refusal is behind us: the writes.
        deal = None
        if handoff:
            opened_at = timezone.now()
            deal = Deal.objects.create(
                company_id=company_id, lead=lead, deal_type=submission.deal_type,
                opened_by_id=actor.membership_id, opened_at=opened_at,
                # D2.3b-1 [PROP]: the editable Under contract date starts as the opening's local date.
                under_contract_on=business_date(company_timezone, opened_at),
                **submission.deal_fields,
            )
            for role, holder in new_seats.items():
                LeadSeat.objects.create(company_id=company_id, lead=lead, role=role, membership=holder)
        extra = {}
        if open_deal is not None:
            open_deal.status, open_deal.cancelled_at = Deal.Status.CANCELLED, timezone.now()
            open_deal.version += 1
            open_deal.save(update_fields=["status", "cancelled_at", "version", "updated_at"])
            extra["cancelled_deal"] = str(open_deal.pk)
        note = None
        if submission.note is not None:
            note = LeadNote.objects.create(company_id=company_id, lead=lead, author_id=actor.membership_id, body=submission.note)

        def record(history):
            row = submission.record(company_id, lead, history, note, request_id, fingerprint, deal=deal)
            row.set_actor(actor)
            row.save()
            return {"gate_record": str(row.pk), **extra, **({"deal": str(deal.pk)} if deal is not None else {})}

        _write_move(actor, company_id, lead, target, "", after_history=record)
        for role, holder in sorted(new_seats.items()):
            _event(lead, actor, c.SEAT_ASSIGNED, role=role, membership=str(holder.pk), previous=None)
        if note is not None:
            _event(lead, actor, c.NOTE_ADDED, note=str(note.pk), pinned=False)
        return Result(lead, True)


def _open_deal(lead):
    """The lead's open Deal (at most one), read under the lead lock: Deals are only written under it."""
    return Deal.objects.filter(company_id=lead.company_id, lead=lead, status=Deal.Status.OPEN).first()


def _handoff_state(lead, submission):
    """
    Step 7 of the hand-off (module notes), under the lead lock: refuse a lead with any Deal, and a
    chosen holder that differs from a seat's current one. Returns the seats to fill ({role: holder}):
    the chosen holders whose seat is empty (a seat already held by the chosen member is kept as is).
    """
    statuses = set(Deal.objects.filter(company_id=lead.company_id, lead=lead).values_list("status", flat=True))
    if Deal.Status.OPEN in statuses:
        raise AccessValidationError("deal_already_open", "This lead already has an open deal.")
    if statuses:
        raise AccessValidationError(
            "recontract_not_supported", "This lead had a deal before; contracting it again is not supported.",
        )
    roles = set(move_gates.HANDOFF_SEAT_FIELDS.values())
    current = dict(LeadSeat.objects.filter(lead=lead, role__in=roles).values_list("role", "membership_id"))
    taken = [
        name for name, role in move_gates.HANDOFF_SEAT_FIELDS.items()
        if role in submission.holders and role in current and current[role] != submission.holders[role].pk
    ]
    if taken:
        raise SeatAlreadyHeld(taken)
    return {role: holder for role, holder in submission.holders.items() if role not in current}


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
