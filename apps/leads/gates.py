"""
Stage L1b-1: LEO's "move gates", the forms some stage moves require. THE ONE PLACE for them.

Spec (Reverse Engineering Specification, "Move gates"): "Stage moves can open a required form.
These are the manual's standard gates, and admins can move some."

  Move to                      Asks for
  Comping column               Asking price, timeframe, underwriter (required)
  Offer Ready                  Comps, ARV, cash and novation offer figures, notes
  Offers Made                  Deal type, offer amount
  Under Contract               Deal type, contract price, projected fee, Operation rep, TC
  Contact, cold or dead        Whether the bot and drip continue; a reason for dead or cold
  Agent Needed / Marketing     Optional lookups (no requirement)

and, observed live: "While Pre-Operation hold is off, moves into Under Contract, Pre Operation are
refused." Settings → Deals: dead reasons are "asked when a lead is marked Dead", cold reasons
"asked when moving to a cold board", cancellation reasons "asked when a deal is moved to Cancelled".

What L1b-1 does with them (nothing is silently allowed):

  * Pre-Operation hold: the clone has no hold (LEO's is off by default in the inspected workspace),
    so a move into ``active_leads / under_contract_pre_operation`` is REFUSED, exactly as observed
    (``pre_operation_hold_off``).
  * Every other gate needs information the clone cannot record yet (deal type, comps, timeframe,
    contract figures, the dead / cold / cancellation reason lists, and the underwriter, Operation
    rep and TC seats, which arrive with L1b-2). A move into a gated destination is REFUSED with
    ``move_form_unavailable`` and the gate's requirements, until that gate's form is implemented.
    This keeps the clone from claiming parity with unrestricted moves.
  * The bot-and-drip choice on contact / cold / dead columns is not a requirement here: there is no
    bot or drip yet, so there is nothing to continue or stop (revisit with Automations).

Mapping (from the inspected workspace's default configuration; gates live in Automations and can be
moved by admins, which the clone does not model yet). Stages are matched by their stable keys, so a
renamed built-in stage keeps its gate; custom boards and stages have none.

  * Comping column -> ``active_leads / due_dilligence`` (the "Needs Comps hand-off" automation runs
    on Due Dilligence there; "Needs To Be Comped" is an automation name, not a stage).
  * Offer Ready -> ``active_leads / offer_ready``; Offers Made -> ``active_leads / offers_made``.
  * Under Contract -> entering the ``under_contract`` board from another board (the Sales board shows
    the Operations board as one "Under Contract" column; dropping a card there is the hand-off).
  * Cold -> entering the ``cold_leads`` board; dead -> entering the ``dead_leads`` board.
  * Cancelled -> ``canceled_and_stuck / cancelled``.

UNRESOLVED (not gated, documented): the Under Contract board's own "Cancel" stage (the spec does not
say whether it asks for a cancellation reason), moves between stages inside the cold or dead boards,
and which gates an admin has moved.

D2.2c-3 H3: Under Contract is SUPPORTED, and only for a lead coming from a Sales board (the
hand-off: deal, Dispo / TC seats and gate record in one transaction, ``editing``). A lead entering the
Under Contract board from another Operations board moves as an ordinary move, with no form.

D2.2c-1 (read-only): the move-forms definitions (``move_forms``) and the board's gate hints
(``board.overview``) describe these gates, using ``gate_into`` and ``Gate.supported``. Describing a
gate does not make it passable.

D2.2c-2 Phase 2: Cold, Dead and Cancelled are SUPPORTED: a move through one of them passes only
with its form (``move_gates``), and a move without the form is refused with ``move_form_required``
(409, with the gate and its ``supported`` flag). Every other gate is still unsupported and refused as
before (``move_form_unavailable``, ``pre_operation_hold_off``), form or not. This module stays the one
place that decides whether, and through which gate, a destination is entered.

Automation-only stages (LEO: Cold Leads Responding and Resurfaced, "AI ONLY"): ``refuse_automation_only``
refuses a manual move into one (409 ``stage_automation_only``) before any gate is considered, for a
plain move and a gated submission alike, from the same board or another. Which stages they are is
decided by ``apps.pipelines.automation`` (read through ``Stage.manual_move``), not here.

D1a-2b: ``destination_restriction`` states, per stage, the refusals that hold for EVERY manual move
into it (automation-only, an operational hold such as Pre-Operation), for the board API's
``move_restriction``. It is derived from the rules above and decides nothing: the move service
still refuses on its own.
"""

from dataclasses import dataclass

from apps.access.exceptions import AccessValidationError


@dataclass(frozen=True)
class Gate:
    key: str
    requires: tuple
    supported: bool = False  # True once the clone can record everything the gate asks for


class MoveBlocked(AccessValidationError):
    """
    A refused move (409). ``gate``: the server's gate, or None (``gate_mismatch`` for a destination
    without one). ``show_supported``: the response's gate also carries ``supported`` (the D2.2c-2
    codes ``move_form_required`` and ``gate_mismatch``; the older refusals keep ``{key, requires}``).
    """

    def __init__(self, code, message, gate, *, show_supported=False, stage=None):
        super().__init__(code, message)
        self.gate = gate
        self.show_supported = show_supported
        self.stage = stage  # the refused destination (``stage_automation_only`` only)


PRE_OPERATION_HOLD = Gate("pre_operation_hold", ())
COMPING = Gate("comping", ("asking_price", "timeframe", "underwriter"))
OFFER_READY = Gate("offer_ready", ("comps", "arv", "cash_mao", "novation_mao", "notes"))
OFFERS_MADE = Gate("offers_made", ("deal_type", "offer_amount"))
# D2.2c-3 H3: the hand-off form is implemented (``move_gates``; deal, seats and record in ``editing``).
UNDER_CONTRACT = Gate("under_contract", ("deal_type", "contract_price", "projected_fee", "operation_rep", "tc"),
                      supported=True)
# D2.2c-2 Phase 2: their forms are implemented (``move_gates``).
COLD = Gate("cold", ("cold_reason",), supported=True)
DEAD = Gate("dead", ("dead_reason",), supported=True)
CANCELLED = Gate("cancelled", ("cancellation_reason",), supported=True)

# (board key, stage key) -> gate, applied whenever the lead enters that stage from another one.
STAGE_GATES = {
    ("active_leads", "due_dilligence"): COMPING,
    ("active_leads", "offer_ready"): OFFER_READY,
    ("active_leads", "offers_made"): OFFERS_MADE,
    ("canceled_and_stuck", "cancelled"): CANCELLED,
}
# board key -> gate, applied when the lead enters that board from another board.
# D2.2c-3 H3 [OWNER]: the Under Contract gate (the hand-off) applies only when the lead comes from a
# SALES board (``HANDOFF_ORIGIN_KINDS``); entering it from another Operations board is an ordinary move.
BOARD_GATES = {
    "under_contract": UNDER_CONTRACT,
    "cold_leads": COLD,
    "dead_leads": DEAD,
}


# Every gate, in a fixed order (the move-forms definitions list them in this order).
ALL_GATES = (UNDER_CONTRACT, COLD, DEAD, CANCELLED, PRE_OPERATION_HOLD, COMPING, OFFER_READY, OFFERS_MADE)


SALES_KIND, OPERATIONS_KIND = "sales", "operations"  # ``apps.pipelines.models.Board.Kind`` values
HANDOFF_ORIGIN_KINDS = frozenset({SALES_KIND})


def gate_into(to_board_key, to_stage_key, *, cross_board, from_kind=SALES_KIND):
    """
    The gate for entering ``to_board_key / to_stage_key``, from another board (``cross_board``)
    or from another stage of the same board. THE rule: ``gate_for`` (the move service) and the
    board's gate hints both use it. ``from_kind`` is the origin board's kind; it matters only for
    the Under Contract gate (Sales origin only). The board's hints describe an entry from a Sales
    board (the default), which is where the hand-off column and the stage picker's hand-off live.
    """
    if (to_board_key, to_stage_key) == ("active_leads", "under_contract_pre_operation"):
        return PRE_OPERATION_HOLD
    if cross_board and to_board_key in BOARD_GATES:
        gate = BOARD_GATES[to_board_key]
        if gate is UNDER_CONTRACT and from_kind not in HANDOFF_ORIGIN_KINDS:
            return STAGE_GATES.get((to_board_key, to_stage_key))
        return gate
    return STAGE_GATES.get((to_board_key, to_stage_key))


def gate_for(from_board, from_stage, to_board, to_stage):
    """The gate a move must pass, or None. Arguments are Board / Stage rows."""
    return gate_into(to_board.key, to_stage.key, cross_board=to_board.pk != from_board.pk, from_kind=from_board.kind)


def refusal_code(gate):
    """The 409 code a move through ``gate`` gets while the gate is not supported."""
    return "pre_operation_hold_off" if gate is PRE_OPERATION_HOLD else "move_form_unavailable"


# Operational holds: gates that refuse every manual move into their destination, from any origin and
# with any form, while the hold is off. The clone models one (LEO's Pre-Operation hold, off).
HOLD_GATES = (PRE_OPERATION_HOLD,)
HOLD_OFF_DETAIL = {
    PRE_OPERATION_HOLD.key: "Moves into Under Contract, Pre Operation are refused while Pre-Operation hold is off.",
}


def refuse_unsupported(gate):
    """Refuse (MoveBlocked) a move through ``gate`` when the clone cannot satisfy it, form or not."""
    if gate is None or gate.supported:
        return
    if gate is PRE_OPERATION_HOLD:
        raise MoveBlocked(refusal_code(gate), HOLD_OFF_DETAIL[gate.key], gate)
    raise MoveBlocked(
        refusal_code(gate),
        "This move needs a form that is not available yet, so the lead was not moved.", gate,
    )


def refuse_automation_only(to_stage):
    """
    Refuse (MoveBlocked, ``stage_automation_only``) a manual move into an automation-only stage
    (``apps.pipelines.automation``), before any gate: no form, supported or not, gets a lead in.
    Both the plain and the gated move call it; ``to_stage.board`` must be loaded.
    """
    if not to_stage.manual_move:
        raise MoveBlocked(
            "stage_automation_only",
            f"Leads enter {to_stage.name} through automation only, so the lead was not moved.", None, stage=to_stage,
        )


@dataclass(frozen=True)
class Restriction:
    """
    Why a manual move into a stage is refused whatever the lead, its origin or its form (D1a-2b).
    ``kind``: ``automation_only`` or ``operational_hold``; ``code``: the 409 code the move service
    answers; ``gate``: the hold's gate key (None for automation-only); ``detail``: a sentence.
    """

    kind: str
    code: str
    gate: str | None
    detail: str


AUTOMATION_ONLY = "automation_only"
OPERATIONAL_HOLD = "operational_hold"
RESTRICTION_KINDS = (AUTOMATION_ONLY, OPERATIONAL_HOLD)
# The refusal codes a restriction names (the move service's own 409 codes).
RESTRICTION_CODES = ("stage_automation_only", "pre_operation_hold_off")


def destination_restriction(stage):
    """
    The Restriction on every manual move into ``stage`` (``stage.board`` loaded), or None. Derived
    from the move service's own rules, in its order: ``refuse_automation_only`` first (the
    automation policy, ``Stage.manual_move``), then an unsupported hold gate that ``gate_into``
    applies on entry from the same board AND from another one. Origin-dependent gates (forms,
    ``move_form_required`` / ``move_form_unavailable``) are not destination restrictions: the
    board view's gate hints describe them. ``is_active`` is reported on its own (``stage_inactive``).
    """
    if not stage.manual_move:
        return Restriction(AUTOMATION_ONLY, "stage_automation_only", None,
                           f"Leads enter {stage.name} through automation only.")
    board_key = stage.board.key
    within = gate_into(board_key, stage.key, cross_board=False)
    entry = gate_into(board_key, stage.key, cross_board=True)
    if within is entry and within in HOLD_GATES and not within.supported:
        return Restriction(OPERATIONAL_HOLD, refusal_code(within), within.key, HOLD_OFF_DETAIL[within.key])
    return None


def check(from_board, from_stage, to_board, to_stage):
    """
    A move WITHOUT a form: refuse (MoveBlocked) an automation-only destination, then every gated
    destination: an unsupported gate as before, a supported one with ``move_form_required`` (send
    the form; ``move_gates``).
    """
    refuse_automation_only(to_stage)
    gate = gate_for(from_board, from_stage, to_board, to_stage)
    refuse_unsupported(gate)
    if gate is not None:
        raise MoveBlocked(
            "move_form_required", "This move needs its form, so the lead was not moved.", gate, show_supported=True,
        )
