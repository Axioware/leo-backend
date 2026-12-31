"""
Stage D2.2c-2 Phase 2: the forms of gated moves: validation, the gate record, and idempotency.

A move that carries a ``form`` is a gated submission (``editing.move_lead``). The SERVER decides the
gate from the destination (``gates.gate_for``); ``form.gate`` is only the client's claim, checked
against it (``gate_mismatch``). This module validates the form against that gate and builds what
the move service writes. It never decides whether a destination is gated.

Form fields per gate (design section 6.1; requiredness rules section 9, server rules approved by the
owner, LEO basis mostly [INF]):

  cold       gate, reason                    reason required (a cold MoveReason). No note field [LEO].
  dead       gate, reason, note              reason required (a dead MoveReason); note optional [LEO]
  cancelled  gate, category, reason, note    category required; reason required when the category has
                                             at least one ENABLED reason, refused when it has none (Title
                                             Issues [LEO]: no reason step); note required when the chosen
                                             reason ``requires_note`` ("Other" [DOC]), optional otherwise

  * Options are looked up in the URL's company only: absent and another company's are both
    ``option_not_found``. A disabled option is ``option_disabled``; a cancellation reason of another
    category is ``option_wrong_category``.
  * A note is trimmed; empty (or null) means no note; at most ``NOTE_MAX`` characters (the notes API's
    limit). A stored note is an ordinary ``LeadNote``; the gate record keeps its id, never its text.
  * Any other key is ``unknown_field`` (campaign and bot controls included: deferred).
  * Malformed values (an id that is not a UUID string, a note that is not a string) are ``invalid``.
    The design's field codes did not cover malformed values, so this one code was added (documented
    in the implementation note); nothing else is invented.

  under_contract (D2.2c-3 H3, the hand-off; [OWNER] rules, [LEO] field list)
             gate, deal_type, contract_price, listed_at, projected_fee, scheduled_closing_date,
             contract_sent_on, listing_agreement_sent_on, dispo, tc, note
             deal_type      required: an enabled, not removed DealType of the company. Its STABLE key
                            picks the variant (``deal_types.LISTING_KEYS``: Retail Listing).
             contract_price required for a contract type; ``not_allowed`` for a listing type
             listed_at      required for a listing type; ``not_allowed`` for a contract type
             projected_fee  required for every type
             scheduled_closing_date  optional (any type)
             contract_sent_on        optional for a contract type; ``not_allowed`` for a listing type
             listing_agreement_sent_on  optional for a listing type; ``not_allowed`` for a contract type
             dispo          the Dispo (``operations``) seat holder: required, except for a listing type
             tc             the TC seat holder: always required
             note           optional (as for dead)
    Amounts: a JSON number or a decimal string, 0 or more, at most 12 digits before and 2 after the
    point (the lead money fields' rule); dates: ``YYYY-MM-DD``. Anything else is ``invalid``. A
    variant field sent as null or "" counts as not sent. Holders are checked with
    ``seats.handoff_holders`` (active member of this company, active account, not Read Only, the
    seat's active job role): ``seat_holder_not_found`` / ``seat_holder_read_only`` /
    ``seat_holder_ineligible``, reported on ``dispo`` / ``tc``. The deal type's own errors are
    ``option_not_found`` (absent, another company's or removed) and ``option_disabled``.

Errors: ``move_form_invalid`` (400) carries ``fields``: ``{"<field>": [{"code": "<code>"}]}``, all field
errors at once. LEO's wording and placement are unknown [UNK]: ``detail`` stays generic English.

Idempotency (design sections 7 and 18.2):

  * ``fingerprint``: SHA-256 (hex) of canonical JSON ``{"v": 1, "lead", "board", "stage", "gate",
    "form"}``. UUID strings are lowercased into canonical form and the note is trimmed; everything
    else is kept as sent (so a null and an absent key differ). ``expected_version`` and the actor are
    NOT part of it: the version is a precondition and the actor is compared separately.
  * ``lock_request``: ``pg_advisory_xact_lock`` on a 64-bit hash of (company, request id); every
    submission carrying the same id in a company waits for the previous one, whatever lead it names.
  * ``REQUEST_UNIQUE``: the partial unique index behind it; ``is_request_race`` recognises its
    violation so the move service can run the request again once (it then replays or conflicts).
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import connection
from rest_framework import serializers

from apps.access.exceptions import AccessValidationError
from apps.deal_settings import deal_types as dt
from apps.deal_settings.models import CancellationCategory, CancellationReason, DealType, MoveReason

from . import constants as c
from . import gates, seats
from .models import LeadGateRecord

NOTE_MAX = 10_000  # the notes API's limit (notes.MAX_BODY; a test keeps them equal)
FINGERPRINT_VERSION = 1
REQUEST_UNIQUE = "leads_gaterecord_company_request_unique"

# The gates this module can take a form for, and each one's form keys.
FORM_FIELDS = {
    gates.COLD.key: frozenset({"gate", "reason"}),
    gates.DEAD.key: frozenset({"gate", "reason", "note"}),
    gates.CANCELLED.key: frozenset({"gate", "category", "reason", "note"}),
    gates.UNDER_CONTRACT.key: frozenset({
        "gate", "deal_type", "contract_price", "listed_at", "projected_fee", "scheduled_closing_date",
        "contract_sent_on", "listing_agreement_sent_on", "dispo", "tc", "note",
    }),
}

# D2.2c-3 H3: the hand-off's seat fields (form name -> seat role) and each variant's own fields.
HANDOFF_SEAT_FIELDS = {"dispo": c.OPERATIONS, "tc": c.TC}
CONTRACT_ONLY = ("contract_price", "contract_sent_on")
LISTING_ONLY = ("listed_at", "listing_agreement_sent_on")
_MONEY = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"))
_DATE = serializers.DateField(input_formats=["%Y-%m-%d"])

REQUIRED, NOT_ALLOWED, TOO_LONG, INVALID = "required", "not_allowed", "too_long", "invalid"
OPTION_NOT_FOUND, OPTION_DISABLED, OPTION_WRONG_CATEGORY = "option_not_found", "option_disabled", "option_wrong_category"


class MoveFormInvalid(AccessValidationError):
    def __init__(self, fields):
        super().__init__("move_form_invalid", "Some form fields are not valid.")
        self.fields = {name: [{"code": code}] for name, code in sorted(fields.items())}


@dataclass(frozen=True)
class Submission:
    """A validated form: the options and note text the move records."""

    gate: str
    move_reason: MoveReason | None = None
    category: CancellationCategory | None = None
    reason: CancellationReason | None = None
    note: str | None = None
    # under_contract (D2.2c-3 H3): the deal type, the Deal's figures and dates, the seat holders.
    deal_type: DealType | None = None
    deal_fields: dict = field(default_factory=dict)
    holders: dict = field(default_factory=dict)  # seat role -> CompanyMembership

    def record(self, company_id, lead, history, note, request_id, fingerprint_, deal=None):
        """The gate record for this submission (unsaved; the caller sets the actor and saves it)."""
        chosen = self.move_reason or self.reason
        return LeadGateRecord(
            company_id=company_id, lead=lead, history=history, gate=self.gate, deal=deal,
            move_reason=self.move_reason, move_reason_kind=self.move_reason.kind if self.move_reason else None,
            cancellation_category=self.category, cancellation_reason=self.reason,
            option_key=chosen.key if chosen else "", option_label=chosen.label if chosen else "",
            category_key=self.category.key if self.category else "",
            category_label=self.category.label if self.category else "",
            note=note, request_id=request_id, request_fingerprint=fingerprint_,
        )


# --- the claimed gate --------------------------------------------------------------------------


def check_claim(form, gate):
    """``form.gate`` must name ``gate`` (the server's): missing or malformed is ``move_form_invalid``."""
    claimed = form.get("gate")
    if claimed is None or claimed == "":
        raise MoveFormInvalid({"gate": REQUIRED})
    if not isinstance(claimed, str):
        raise MoveFormInvalid({"gate": INVALID})
    if claimed != gate.key:
        raise gates.MoveBlocked("gate_mismatch", "The form is not the one this move needs.", gate, show_supported=True)


# --- field readers -----------------------------------------------------------------------------


def _id(form, name):
    """(UUID or None, error code or None). Absent, null and "" mean not given."""
    value = form.get(name)
    if value is None or value == "":
        return None, None
    if not isinstance(value, str):
        return None, INVALID
    try:
        return uuid.UUID(value), None
    except ValueError:
        return None, INVALID


def _note(form):
    """(trimmed text or None, error code or None)."""
    value = form.get("note")
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, INVALID
    value = value.strip()
    if not value:
        return None, None
    if len(value) > NOTE_MAX:
        return None, TOO_LONG
    return value, None


def _move_reason(company_id, kind, form, errors):
    reason_id, code = _id(form, "reason")
    if code or reason_id is None:
        errors["reason"] = code or REQUIRED
        return None
    row = MoveReason.objects.filter(company_id=company_id, kind=kind, pk=reason_id).first()
    if row is None:
        errors["reason"] = OPTION_NOT_FOUND
    elif not row.is_enabled:
        errors["reason"] = OPTION_DISABLED
    else:
        return row
    return None


def _cancellation(company_id, form, errors):
    category = reason = None
    category_id, code = _id(form, "category")
    if code or category_id is None:
        errors["category"] = code or REQUIRED
    else:
        category = CancellationCategory.objects.filter(company_id=company_id, pk=category_id).first()
        if category is None:
            errors["category"] = OPTION_NOT_FOUND
        elif not category.is_enabled:
            errors["category"], category = OPTION_DISABLED, None

    reason_id, code = _id(form, "reason")
    if code:
        errors["reason"] = code
    elif category is not None:
        has_reasons = CancellationReason.objects.filter(company_id=company_id, category=category, is_enabled=True).exists()
        if reason_id is None:
            if has_reasons:
                errors["reason"] = REQUIRED
        elif not has_reasons:
            errors["reason"] = NOT_ALLOWED
        else:
            row = CancellationReason.objects.filter(company_id=company_id, pk=reason_id).first()
            if row is None:
                errors["reason"] = OPTION_NOT_FOUND
            elif row.category_id != category.pk:
                errors["reason"] = OPTION_WRONG_CATEGORY
            elif not row.is_enabled:
                errors["reason"] = OPTION_DISABLED
            else:
                reason = row
    return category, reason


def _value(form, name):
    """The sent value, or None when absent, null or ""."""
    value = form.get(name)
    return None if value is None or value == "" else value


def _parse(reader, value):
    """(parsed value or None, error code or None)."""
    if isinstance(value, bool) or isinstance(value, (list, dict)):
        return None, INVALID
    try:
        return reader.run_validation(value), None
    except serializers.ValidationError:
        return None, INVALID


def _deal_type(company_id, form, errors):
    type_id, code = _id(form, "deal_type")
    if code or type_id is None:
        errors["deal_type"] = code or REQUIRED
        return None
    row = DealType.objects.filter(company_id=company_id, pk=type_id).first()
    if row is None or row.removed_at is not None:
        errors["deal_type"] = OPTION_NOT_FOUND
    elif not row.is_enabled:
        errors["deal_type"] = OPTION_DISABLED
    else:
        return row
    return None


def _handoff(company_id, form, errors):
    """Deal type, figures, dates and seat holders of an Under Contract form (errors collected)."""
    deal_type = _deal_type(company_id, form, errors)
    listing = deal_type.key in dt.LISTING_KEYS if deal_type is not None else None
    values = {}
    for name in ("contract_price", "listed_at", "projected_fee"):
        raw = _value(form, name)
        if raw is not None:
            values[name], code = _parse(_MONEY, raw)
            if code:
                errors[name] = code
    for name in ("scheduled_closing_date", "contract_sent_on", "listing_agreement_sent_on"):
        raw = _value(form, name)
        if raw is not None:
            values[name], code = _parse(_DATE, raw)
            if code:
                errors[name] = code
    if _value(form, "projected_fee") is None:
        errors["projected_fee"] = REQUIRED
    if listing is not None:
        own, other = (LISTING_ONLY, CONTRACT_ONLY) if listing else (CONTRACT_ONLY, LISTING_ONLY)
        for name in other:
            if _value(form, name) is not None:
                errors[name] = NOT_ALLOWED
        amount = own[0]
        if _value(form, amount) is None:
            errors[amount] = REQUIRED

    wanted = {}
    for name, role in HANDOFF_SEAT_FIELDS.items():
        member_id, code = _id(form, name)
        if code:
            errors[name] = code
        elif member_id is not None:
            wanted[role] = member_id
        elif name == "tc" or listing is False:
            errors[name] = REQUIRED  # Dispo is optional only for a listing type
    holders, problems = seats.handoff_holders(company_id, wanted, lock=True)
    for name, role in HANDOFF_SEAT_FIELDS.items():
        if role in problems:
            errors[name] = problems[role]
    deal_fields = {name: value for name, value in values.items() if value is not None}
    return deal_type, deal_fields, holders


def validate(company_id, gate, form):
    """
    The validated ``Submission`` for ``form`` through ``gate`` (whose claim ``check_claim`` accepted),
    or ``unknown_field`` / ``move_form_invalid``. Read-only: options are re-read here, inside the
    move's transaction, after the company row lock their writers also take.
    """
    allowed = FORM_FIELDS[gate.key]
    unknown = sorted(set(form) - allowed)
    if unknown:
        raise AccessValidationError("unknown_field", f"Unknown form field(s): {', '.join(unknown)}.")
    errors = {}
    if gate.key == gates.UNDER_CONTRACT.key:
        deal_type, deal_fields, holders = _handoff(company_id, form, errors)
        note, code = _note(form)
        if code:
            errors["note"] = code
        if errors:
            raise MoveFormInvalid(errors)
        return Submission(gate.key, note=note, deal_type=deal_type, deal_fields=deal_fields, holders=holders)
    if gate.key in (gates.COLD.key, gates.DEAD.key):
        move_reason = _move_reason(company_id, gate.key, form, errors)
        note = None
        if gate.key == gates.DEAD.key:
            note, code = _note(form)
            if code:
                errors["note"] = code
        if errors:
            raise MoveFormInvalid(errors)
        return Submission(gate.key, move_reason=move_reason, note=note)

    category, reason = _cancellation(company_id, form, errors)
    note, code = _note(form)
    if code:
        errors["note"] = code
    elif reason is not None and reason.requires_note and note is None:
        errors["note"] = REQUIRED
    if errors:
        raise MoveFormInvalid(errors)
    return Submission(gates.CANCELLED.key, category=category, reason=reason, note=note)


# --- idempotency -------------------------------------------------------------------------------


def _normalised(name, value):
    if isinstance(value, str):
        if name == "note":
            return value.strip()
        try:
            return str(uuid.UUID(value))
        except ValueError:
            return value
    return value


def fingerprint(lead_id, board_id, stage_id, form):
    """SHA-256 (hex, 64 characters) of the normalised submission; see the module notes."""
    payload = {
        "v": FINGERPRINT_VERSION,
        "lead": str(lead_id).lower(), "board": str(board_id).lower(), "stage": str(stage_id).lower(),
        "gate": form.get("gate"),
        "form": {name: _normalised(name, value) for name, value in form.items() if name != "gate"},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def advisory_key(company_id, request_id):
    digest = hashlib.sha256(f"leads.gate_request:{company_id}:{request_id}".lower().encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def lock_request(company_id, request_id):
    """Transaction-scoped advisory lock on (company, request id). PostgreSQL only (SQLite has none)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [advisory_key(company_id, request_id)])


def is_request_race(exc):
    """True when ``exc`` (an IntegrityError) is a violation of ``REQUEST_UNIQUE``."""
    diag = getattr(exc.__cause__, "diag", None)
    if diag is not None and getattr(diag, "constraint_name", None):
        return diag.constraint_name == REQUEST_UNIQUE
    text = str(exc)
    return REQUEST_UNIQUE in text or "leads_leadgaterecord.company_id, leads_leadgaterecord.request_id" in text


def same_request(record, lead_id, actor, fingerprint_):
    """Whether ``record`` is this very submission: same lead, same actor, same fingerprint."""
    return (
        str(record.lead_id) == str(lead_id)
        and (record.source, record.actor_id, record.operator_id) == (actor.source, actor.membership_id, actor.user_id)
        and record.request_fingerprint == fingerprint_
    )
