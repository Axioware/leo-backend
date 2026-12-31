"""
Stage D2.2c-1: the move-form options a company starts with, and the one place that creates them.

EVIDENCE. Labels are verbatim; keys are this clone's stable machine identities (implementation
decision). [LEO] direct live observation, [DOC] the supplied specification, [INF] inferred, [UNK] unknown.

  Cold reasons [DOC] [LEO]: Low equity, Price too high, Not ready.
  Dead reasons [LEO]: 18, in the live order. The specification's list [DOC] has the first 17; the
    18th, "Contract Cancelled", was observed live, which resolves the earlier discrepancy (D2.2c-1a).
  Cancellation [DOC] [LEO]: four categories, each "Other" reason needs a note; Title Issues has NO
    reasons (none are invented). Seller Issues has ONE combined reason, "Seller backed out / Ghosted
    us" [LEO], not two.

WHAT SEEDING DOES. ``ensure_default_move_options`` only ever ADDS what is missing, by key:
  * a missing cold or dead reason (identified by kind + key);
  * a missing cancellation category, together with its default reasons.
It never re-adds a reason to a category that already exists (as ``ensure_default_boards`` never
re-adds a stage to an existing board), and never renames, reorders, re-enables, disables or
deletes anything, so a company's own changes and added options survive every run.

So a company seeded BEFORE D2.2c-1a would gain "Contract Cancelled" on its next run (a missing
dead reason), but its existing Seller Issues category would keep whatever reasons it has: the
seeder never merges, renames or deletes. No database had been seeded when the defaults changed.
"""

from django.db import transaction

from apps.accounts.models import Company
from apps.common.retry import retry_on_deadlock

from . import deal_types as dt
from .models import CancellationCategory, CancellationReason, DealType, MoveReason

COLD_REASONS = (
    ("low_equity", "Low equity"),
    ("price_too_high", "Price too high"),
    ("not_ready", "Not ready"),
)

DEAD_REASONS = (
    ("sold", "Sold"),
    ("not_selling", "Not Selling"),
    ("listed", "Listed"),
    ("wrong_number", "Wrong Number"),
    ("non_seller", "Non Seller"),
    ("spam", "Spam"),
    ("not_motivated", "Not Motivated"),
    ("price_too_high", "Price Too High"),
    ("unresponsive", "Unresponsive"),
    ("duplicate", "Duplicate"),
    ("out_of_market", "Out of Market"),
    ("seller_backed_out", "Seller Backed Out"),
    ("underwriting", "Underwriting"),
    ("title_issues", "Title Issues"),
    ("opted_out", "Opted Out"),
    ("no_equity", "No Equity"),
    ("mobile_home_on_leased_land", "Mobile Home on Leased Land"),
    ("contract_cancelled", "Contract Cancelled"),  # [LEO] live; absent from the specification's list
)

# (category key, label, [(reason key, label, requires_note), ...])
CANCELLATION = (
    ("underwriting", "Underwriting", [
        ("overestimated_arv_list_price", "Overestimated ARV / List Price", False),
        ("underestimated_rehab_budget", "Underestimated Rehab Budget", False),
        ("other", "Other", True),
    ]),
    ("seller_issues", "Seller Issues", [
        ("seller_backed_out_ghosted_us", "Seller backed out / Ghosted us", False),  # [LEO] one combined reason
        ("seller_owes_too_much", "Seller owes too much", False),
        ("other", "Other", True),
    ]),
    ("title_issues", "Title Issues", []),  # [DOC] "(empty)" [LEO]: no reasons
    ("seller_not_disclosing", "Seller Not Disclosing", [
        ("seller_misled_us_on_condition", "Seller misled us on condition", False),
        ("seller_was_unaware_of_condition", "Seller was unaware of condition", False),
        ("other", "Other", True),
    ]),
)

DEFAULT_REASONS = ((MoveReason.Kind.COLD, COLD_REASONS), (MoveReason.Kind.DEAD, DEAD_REASONS))


def _missing(company_id, present_reasons, present_categories):
    """Unsaved rows for every default whose key is not present (reasons: (kind, key))."""
    reasons, categories, children = [], [], []
    for kind, specs in DEFAULT_REASONS:
        for position, (key, label) in enumerate(specs):
            if (kind, key) not in present_reasons:
                reasons.append(MoveReason(company_id=company_id, kind=kind, key=key, label=label,
                                          position=position, is_builtin=True))
    for position, (key, label, reason_specs) in enumerate(CANCELLATION):
        if key in present_categories:
            continue  # an existing category is left exactly as it is
        category = CancellationCategory(company_id=company_id, key=key, label=label, position=position, is_builtin=True)
        categories.append(category)
        children += [
            CancellationReason(company_id=company_id, category=category, key=r_key, label=r_label, position=i,
                               requires_note=note, is_builtin=True)
            for i, (r_key, r_label, note) in enumerate(reason_specs)
        ]
    return reasons, categories, children


def _insert(reasons, categories, children):
    if reasons:
        MoveReason.objects.bulk_create(reasons)
    if categories:
        CancellationCategory.objects.bulk_create(categories)
    if children:
        CancellationReason.objects.bulk_create(children)
    return _describe(reasons, categories, children)


def _describe(reasons, categories, children):
    return (
        [f"{r.kind}_reason {r.key}" for r in reasons]
        + [f"cancellation_category {c.key}" for c in categories]
        + [f"cancellation_reason {r.category.key}/{r.key}" for r in children]
    )


def _present(company_id):
    reasons = set(MoveReason.objects.filter(company_id=company_id).values_list("kind", "key"))
    categories = set(CancellationCategory.objects.filter(company_id=company_id).values_list("key", flat=True))
    return reasons, categories


@retry_on_deadlock
def ensure_default_move_options(company):
    """
    Add the default options the company is missing; returns what was created (descriptions).
    Idempotent. For any existing company (the Django admin, the backfill command).

    Locks the company row first (FOR NO KEY UPDATE, as ``ensure_default_boards`` does), so two
    callers for one company run one after the other. Runs inside the caller's transaction when
    there is one; no savepoint.
    """
    company_id = getattr(company, "pk", company)
    with transaction.atomic(savepoint=False):
        Company.objects.select_for_update(no_key=True).get(pk=company_id)
        return _insert(*_missing(company_id, *_present(company_id)))


def seed_new_company_move_options(company):
    """
    Every default option for a company INSERTED EARLIER IN THE CALLER'S TRANSACTION
    (``provision_workspace`` only): three INSERTs, no lock and no read, for the reasons given in
    ``apps.pipelines.defaults.seed_new_company_boards``. Any other caller must use
    ``ensure_default_move_options``.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("seed_new_company_move_options must run in the transaction that created the company")
    return _insert(*_missing(getattr(company, "pk", company), frozenset(), frozenset()))


def plan_default_move_options(company):
    """What ``ensure_default_move_options`` would create (descriptions). Reads only."""
    company_id = getattr(company, "pk", company)
    return _describe(*_missing(company_id, *_present(company_id)))


# --- deal types (D2.2c-2 Phase 1) -----------------------------------------------------------
#
# [DOC] the built-in set, in the specification's order; [OWNER] Retail Listing (built-in status
# [UNK], seeded built-in [PROP]). [OWNER] D2.2c-3 H1: Cash MLS and Pending / On Hold / Future
# ([LEO] in the Under Contract deal-type list) are built-in too, appended after Retail Listing so
# every existing position is unchanged. A company seeded before H1 gets them from the next
# ``ensure_default_deal_types`` run (the Django admin or the backfill command); nothing runs it
# automatically.
#
# Seeding only ever ADDS a type whose key is missing. A type that exists (renamed, reordered,
# disabled or removed) is left exactly as it is: nothing is renamed, reordered, re-enabled,
# restored or deleted. These functions are separate from the move-option ones above, which they
# do not change.

DEAL_TYPES = (
    (dt.NOVATION, "Novation"),
    (dt.CASH, "Cash"),
    (dt.CREATIVE, "Creative"),
    (dt.WHOLETAIL, "Wholetail"),
    (dt.FIX_AND_FLIP, "Fix and Flip"),
    (dt.BUY_AND_HOLD, "Buy and Hold"),
    (dt.JV, "JV"),
    (dt.RETAIL_LISTING, "Retail Listing"),
    (dt.CASH_MLS, "Cash MLS"),
    (dt.PENDING_ON_HOLD_FUTURE, "Pending / On Hold / Future"),
)


def _missing_deal_types(company_id, present):
    return [
        DealType(company_id=company_id, key=key, label=label, position=position, is_builtin=True)
        for position, (key, label) in enumerate(DEAL_TYPES)
        if key not in present
    ]


def _insert_deal_types(rows):
    if rows:
        DealType.objects.bulk_create(rows)
    return [f"deal_type {r.key}" for r in rows]


def _present_deal_types(company_id):
    return set(DealType.objects.filter(company_id=company_id).values_list("key", flat=True))


@retry_on_deadlock
def ensure_default_deal_types(company):
    """
    Add the default deal types the company is missing; returns what was created (descriptions).
    Idempotent. For any existing company (the Django admin, the backfill command).

    Locks the company row first (FOR NO KEY UPDATE, as ``ensure_default_move_options`` does), so
    two callers for one company run one after the other. Runs inside the caller's transaction
    when there is one; no savepoint.
    """
    company_id = getattr(company, "pk", company)
    with transaction.atomic(savepoint=False):
        Company.objects.select_for_update(no_key=True).get(pk=company_id)
        return _insert_deal_types(_missing_deal_types(company_id, _present_deal_types(company_id)))


def seed_new_company_deal_types(company):
    """
    Every default deal type for a company INSERTED EARLIER IN THE CALLER'S TRANSACTION
    (``provision_workspace`` only): one INSERT, no lock and no read. The caller's transaction
    already holds the company row (it created it, and ``ensure_default_job_roles`` locked it FOR
    NO KEY UPDATE before this runs). Any other caller must use ``ensure_default_deal_types``.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("seed_new_company_deal_types must run in the transaction that created the company")
    return _insert_deal_types(_missing_deal_types(getattr(company, "pk", company), frozenset()))


def plan_default_deal_types(company):
    """What ``ensure_default_deal_types`` would create (descriptions). Reads only."""
    company_id = getattr(company, "pk", company)
    return [f"deal_type {r.key}" for r in _missing_deal_types(company_id, _present_deal_types(company_id))]
