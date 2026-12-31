"""
Automation-only stages: stages a lead enters only through automation, never by a manual move.
THE ONE PLACE for that policy.

LEO (observed live, Lead Detail stage picker): Cold Leads "Responding" and "Resurfaced" are marked
AI ONLY, greyed out and cannot be selected.

The clone has no automations yet, so nothing moves a lead into them today; the policy is enforced
by the move service (``apps.leads.gates.refuse_automation_only``: 409 ``stage_automation_only``,
plain move or gated form alike) and exposed by the board API (``Stage.manual_move``). Both read it
from here through ``Stage.manual_move``, so the stage keys are listed nowhere else.

Stages are matched by their stable keys, as move gates are: a renamed built-in stage keeps the
policy; custom boards and stages have none.

UNKNOWN: whether a LEO admin can change which stages are AI only (Automations); the clone does not
model that, so the set is fixed. A future automation engine writes the stage itself and must not go
through the manual move service.
"""

# (board key, stage key) of every automation-only stage.
AUTOMATION_ONLY_STAGES = frozenset({
    ("cold_leads", "responding"),
    ("cold_leads", "resurfaced"),
})


def manual_move_allowed(board_key, stage_key):
    """True when a member may move a lead into ``board_key / stage_key`` by hand."""
    return (board_key, stage_key) not in AUTOMATION_ONLY_STAGES
