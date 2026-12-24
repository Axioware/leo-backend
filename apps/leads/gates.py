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
"""

from dataclasses import dataclass

from apps.access.exceptions import AccessValidationError


@dataclass(frozen=True)
class Gate:
    key: str
    requires: tuple
    supported: bool = False  # True once the clone can record everything the gate asks for


class MoveBlocked(AccessValidationError):
    def __init__(self, code, message, gate):
        super().__init__(code, message)
        self.gate = gate


PRE_OPERATION_HOLD = Gate("pre_operation_hold", ())
COMPING = Gate("comping", ("asking_price", "timeframe", "underwriter"))
OFFER_READY = Gate("offer_ready", ("comps", "arv", "cash_mao", "novation_mao", "notes"))
OFFERS_MADE = Gate("offers_made", ("deal_type", "offer_amount"))
UNDER_CONTRACT = Gate("under_contract", ("deal_type", "contract_price", "projected_fee", "operation_rep", "tc"))
COLD = Gate("cold", ("cold_reason",))
DEAD = Gate("dead", ("dead_reason",))
CANCELLED = Gate("cancelled", ("cancellation_reason",))

# (board key, stage key) -> gate, applied whenever the lead enters that stage from another one.
STAGE_GATES = {
    ("active_leads", "due_dilligence"): COMPING,
    ("active_leads", "offer_ready"): OFFER_READY,
    ("active_leads", "offers_made"): OFFERS_MADE,
    ("canceled_and_stuck", "cancelled"): CANCELLED,
}
# board key -> gate, applied when the lead enters that board from another board.
BOARD_GATES = {
    "under_contract": UNDER_CONTRACT,
    "cold_leads": COLD,
    "dead_leads": DEAD,
}


def gate_for(from_board, from_stage, to_board, to_stage):
    """The gate a move must pass, or None. Arguments are Board / Stage rows."""
    if (to_board.key, to_stage.key) == ("active_leads", "under_contract_pre_operation"):
        return PRE_OPERATION_HOLD
    if to_board.pk != from_board.pk and to_board.key in BOARD_GATES:
        return BOARD_GATES[to_board.key]
    return STAGE_GATES.get((to_board.key, to_stage.key))


def check(from_board, from_stage, to_board, to_stage):
    """Refuse (MoveBlocked) a move whose gate the clone cannot satisfy."""
    gate = gate_for(from_board, from_stage, to_board, to_stage)
    if gate is None or gate.supported:
        return
    if gate is PRE_OPERATION_HOLD:
        raise MoveBlocked(
            "pre_operation_hold_off",
            "Moves into Under Contract, Pre Operation are refused while Pre-Operation hold is off.", gate,
        )
    raise MoveBlocked(
        "move_form_unavailable",
        "This move needs a form that is not available yet, so the lead was not moved.", gate,
    )
