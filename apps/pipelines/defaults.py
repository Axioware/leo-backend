"""
Stage L1a: the boards and stages a company starts with, and the one function that creates them.

EVIDENCE. The boards and stages below are the configuration OBSERVED in the inspected LEO
workspace (spec: Settings, Pipelines, "Observed configuration"), names verbatim, including LEO's
spelling "Due Dilligence" and the stage "Under Contract, Pre Operation" (one stage: the spec
separates stages with semicolons). Whether a brand-new LEO workspace starts with exactly these is
NOT verified; neither is which boards LEO itself treats as built in (all seven are seeded as
built in here), nor the stage colours (left empty). Protected stages follow the spec's rule that
"the New and Dead stages can only be renamed": the first "New Leads" stages and "Dead".

``ensure_default_boards`` is the one place that creates them: called by ``provision_workspace``
and the Django admin when a company is created, and by the ``seed_default_boards`` command for
existing companies. It only ever ADDS a missing board, identified by its key, together with that
board's stages. It never re-adds a stage to a board that exists (a team may have deleted it),
never renames, reorders, reactivates or deletes anything.
"""

from django.db import transaction

from apps.accounts.models import Company
from apps.common.retry import retry_on_deadlock

from .models import Board, Stage

SALES, OPERATIONS = Board.Kind.SALES, Board.Kind.OPERATIONS

# (board key, board name, kind, [(stage key, stage name, protected), ...])
DEFAULT_BOARDS = (
    ("active_leads", "Active Leads", SALES, [
        ("new_leads", "New Leads", True),
        ("discovery", "Discovery", False),
        ("contact_made", "Contact Made", False),
        ("due_dilligence", "Due Dilligence", False),
        ("offer_ready", "Offer Ready", False),
        ("offers_made", "Offers Made", False),
        ("under_contract_pre_operation", "Under Contract, Pre Operation", False),
    ]),
    ("on_market", "On Market", SALES, [
        ("new_leads", "New Leads", True),
        ("no_contact_made", "No Contact Made", False),
        ("contact_made", "Contact Made", False),
    ]),
    ("cold_leads", "Cold Leads", SALES, [
        ("unresponsive", "Unresponsive", False),
        ("nurture", "Nurture", False),
        ("responding", "Responding", False),
        ("resurfaced", "Resurfaced", False),
        ("offer_made_cold", "Offer Made Cold", False),
    ]),
    ("dead_leads", "Dead Leads", SALES, [
        ("sold", "Sold", False),
        ("not_selling", "Not Selling", False),
        ("dead", "Dead", True),
    ]),
    ("under_contract", "Under Contract", OPERATIONS, [
        ("under_contract", "Under Contract", False),
        ("agent_needed", "Agent Needed", False),
        ("found_agent", "Found Agent", False),
        ("agent_hired", "Agent Hired", False),
        ("marketing_on_market", "Marketing / On Market", False),
        ("evaluating_offers", "Evaluating Offers", False),
        ("accepted_offer_pending_deposit", "Accepted Offer / Pending Deposit", False),
        ("in_escrow", "In Escrow", False),
        ("contingent_inspection", "Contingent (Inspection)", False),
        ("contingent_loan", "Contingent (Loan)", False),
        ("clear_to_close", "Clear To Close", False),
        ("on_hold", "On Hold", False),
        ("flip_sale", "Flip/Sale", False),
        ("pending_price_adjustment", "Pending Price Adjustment", False),
        ("cancel", "Cancel", False),
    ]),
    ("canceled_and_stuck", "Canceled & Stuck", OPERATIONS, [
        ("resolved_soon", "Resolved Soon", False),
        ("stuck", "Stuck", False),
        ("memorandum", "Memorandum", False),
        ("lawsuit", "Lawsuit", False),
        ("cancelled", "Cancelled", False),
    ]),
    ("closed", "Closed", OPERATIONS, [
        ("closed", "Closed", False),
    ]),
)

# Where a manually created lead lands. Inferred (spec: a new lead "enters Active Leads"; the LEO
# New Lead form has no board or stage field). Vendor-specific boards come with lead intake.
INTAKE_BOARD_KEY, INTAKE_STAGE_KEY = "active_leads", "new_leads"


def _missing(company_id, present):
    """Unsaved Board and Stage rows for the default boards whose key is not in ``present``."""
    boards, stages = [], []
    for position, (key, name, kind, stage_specs) in enumerate(DEFAULT_BOARDS):
        if key in present:
            continue
        board = Board(company_id=company_id, key=key, name=name, kind=kind, built_in=True, position=position)
        boards.append(board)
        stages += [
            Stage(company_id=company_id, board=board, key=s_key, name=s_name, position=i,
                  built_in=True, is_protected=protected)
            for i, (s_key, s_name, protected) in enumerate(stage_specs)
        ]
    return boards, stages


def _insert(boards, stages):
    if boards:
        Board.objects.bulk_create(boards)  # one INSERT for every board
        Stage.objects.bulk_create(stages)  # one INSERT for every stage of those boards
    return [b.key for b in boards]


@retry_on_deadlock
def ensure_default_boards(company):
    """
    Create the default boards (with their stages) the company is missing. Returns the keys of the
    boards created, in ``DEFAULT_BOARDS`` order. Idempotent. For any existing company (the
    Django admin, the backfill command).

    Locks the company row first (FOR NO KEY UPDATE, as ``ensure_default_job_roles`` does), so two
    callers for one company run one after the other. Runs inside the caller's transaction when
    there is one; no savepoint, so a failure rolls back a half-provisioned company too.
    """
    company_id = getattr(company, "pk", company)
    with transaction.atomic(savepoint=False):
        Company.objects.select_for_update(no_key=True).get(pk=company_id)
        present = set(Board.objects.filter(company_id=company_id).values_list("key", flat=True))
        return _insert(*_missing(company_id, present))


def seed_new_company_boards(company):
    """
    All default boards and stages for a company INSERTED EARLIER IN THE CALLER'S TRANSACTION
    (``provision_workspace`` only). Two INSERTs, no lock and no read.

    Why that is safe: the company row is uncommitted, so no other transaction can see the company
    or add boards to it, and it has none yet. ``provision_workspace`` also already holds the row
    lock (taken by ``ensure_default_job_roles``). The (company, key) unique constraint would still
    refuse a second copy. Any other caller must use ``ensure_default_boards``.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("seed_new_company_boards must run in the transaction that created the company")
    return _insert(*_missing(getattr(company, "pk", company), frozenset()))


def plan_default_boards(company):
    """Keys of the default boards ``ensure_default_boards`` would create. Reads only."""
    company_id = getattr(company, "pk", company)
    present = set(Board.objects.filter(company_id=company_id).values_list("key", flat=True))
    return [key for key, *_ in DEFAULT_BOARDS if key not in present]
