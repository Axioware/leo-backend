"""
Stage D2.3b-1: editing a lead's Deal and its Acquisitions section.

Evidence labels: [LEO] live LEO research, [OWNER] owner decision, [PROP] clone decision, [UNK]
unknown.

THE CURRENT DEAL (``current_deal``). The Deal the Lead page shows and these services edit: the
lead's open Deal when it has one (at most one, ``deals_deal_one_open_per_lead``), otherwise its most
recently opened one, whether cancelled or closed [LEO: the latest Deal stays visible]. Ties on
``opened_at`` are broken by ``created_at`` then id, so the choice is deterministic. Re-contracting is
still refused, so in practice a lead has at most one Deal; the rule also holds if that changes.

Two operations, both ``leads.edit`` and both in ONE transaction with the gated move's company-first
lock order (``editing`` module notes):

  1. ``leads.edit`` from the request's effective permissions (no lock);
  2. the company row ``FOR SHARE``: a suspended company is refused (``company_suspended``); the actor
     is re-read and ``leads.edit`` re-resolved from the database (``not_authorized``);
  3. the lead row ``FOR NO KEY UPDATE OF`` the lead (``lead_not_found`` when not visible);
  4. the lead's Deal rows ``FOR NO KEY UPDATE`` (after the lead: Deals are only written under the
     lead lock, the hand-off's order), then the current Deal is chosen;
  5. every version check and every validation; nothing is written before all of them pass;
  6. writes: the lead (one version increment, ``lead_updated``), then the Deal (one version
     increment, ``deal_updated`` on the lead's timeline). A no-op writes nothing.

``update_deal`` (the Dispositions section, the DealType selector and the date): ``buyer_price``,
``revenue``, ``deal_type`` and ``under_contract_on`` of the current Deal, with the Deal's
``expected_version`` (stale: 409 ``deal_version_conflict`` with ``current_version``). A deal id that
is not one of this lead's Deals is ``deal_not_found``; one that is not the current Deal is
``deal_not_current``.

``update_acquisitions`` (one Save for the Acquisitions section [LEO], 12 fields):

  * Lead-owned: ``asking_price``, ``last_offer``, ``arv``, ``cash_mao``, ``rehab_estimate`` (Rehab
    costs), ``novation_mao``, ``offer_pct``, ``list_price``. These are the SAME columns the lead PATCH
    (Additional Details) writes, so both paths always show one value [LEO];
  * Deal-owned: ``contract_price`` (Under contract price), ``projected_fee``, ``deal_type``,
    ``under_contract_on``; plus ``listed_at``, the listing variant of the price [PROP: Retail
    Listing deals have no contract price].

  ``expected_version`` (the lead's) is always required. ``deal_expected_version`` is required when a
  Deal field is sent (``deal_expected_version_required``); a lead without a Deal answers 409
  ``no_deal``. A stale version of EITHER record refuses the whole save, so no partial update.

Deal field rules (``deal_edit_invalid``, 400, all field errors at once):

  * ``deal_type``: an enabled, not removed DealType of the company (``option_not_found`` /
    ``option_disabled``; keeping the current type, even disabled, is allowed). Allowed on open,
    cancelled and closed Deals [LEO].
  * Changing between a contract type and the listing type (Retail Listing) MOVES the variant
    values: ``contract_price`` <-> ``listed_at`` and ``contract_sent_on`` <-> ``listing_agreement_sent_on``
    [PROP, LEO behaviour unobserved [UNK]]: nothing is lost, and changing back restores them.
  * ``contract_price`` on a listing Deal, or ``listed_at`` on a contract Deal (after any type change in
    the same request), is ``not_allowed``. null for the other variant counts as not sent.
  * Amounts are 0 or more; dates and amounts may be cleared with null. Status, company, lead,
    ``opened_at`` and the cancel / close timestamps are never editable here.
"""

from django.db import transaction

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock
from apps.deal_settings import deal_types as dt
from apps.deal_settings.models import DealType
from apps.deals.models import Deal

from . import constants as c
from .editing import EDIT, Result, VersionConflict, _event, _lock_visible, _reauthorize_gated, _save, _text

ACQUISITIONS_LEAD_FIELDS = (
    "asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao", "offer_pct", "list_price",
)
ACQUISITIONS_DEAL_FIELDS = ("contract_price", "listed_at", "projected_fee", "deal_type", "under_contract_on")
DEAL_FIELDS = ("buyer_price", "revenue", "deal_type", "under_contract_on")
_VARIANT_PAIRS = (("contract_price", "listed_at"), ("contract_sent_on", "listing_agreement_sent_on"))
NOT_FOUND, DISABLED, NOT_ALLOWED = "option_not_found", "option_disabled", "not_allowed"


class DealVersionConflict(AccessValidationError):
    def __init__(self, current):
        super().__init__("deal_version_conflict", "The deal was changed by someone else. Reload it and try again.")
        self.current = current


class DealEditInvalid(AccessValidationError):
    """One or more deal fields were refused. ``fields``: {name: [{"code": ...}]}."""

    def __init__(self, problems):
        super().__init__("deal_edit_invalid", "Some deal fields cannot be saved.")
        self.fields = {name: [{"code": code}] for name, code in sorted(problems.items())}


def pick_current(deals, company_id):
    """The current Deal (module notes) among ``deals``, or None. Deals of another company are ignored."""
    own = [d for d in deals if d.company_id == company_id]
    open_ = [d for d in own if d.status == Deal.Status.OPEN]
    pool = open_ or own
    if not pool:
        return None
    return max(pool, key=lambda d: (d.opened_at, d.created_at, str(d.pk)))


def _locked_current_deal(company_id, lead):
    deals = list(
        Deal.objects.select_for_update(no_key=True, of=("self",))
        .select_related("deal_type").filter(company_id=company_id, lead_id=lead.pk)
    )
    return deals, pick_current(deals, company_id)


def _deal_plan(company_id, deal, changes):
    """
    The new values for ``deal`` ({column: value}) from ``changes``, or DealEditInvalid. Reads only.
    ``deal_type`` is resolved here; the variant move is applied before the explicit figures.
    """
    problems, values = {}, {}
    listing = deal.is_listing
    if "deal_type" in changes:
        new_type = DealType.objects.filter(company_id=company_id, pk=changes["deal_type"]).first()
        if new_type is None or new_type.removed_at is not None:
            problems["deal_type"] = NOT_FOUND
        elif new_type.pk != deal.deal_type_id and not new_type.is_enabled:
            problems["deal_type"] = DISABLED
        elif new_type.pk != deal.deal_type_id:
            values["deal_type"] = new_type
            new_listing = new_type.key in dt.LISTING_KEYS
            if new_listing != listing:
                for contract_field, listing_field in _VARIANT_PAIRS:
                    old_field, new_field = (contract_field, listing_field) if new_listing else (listing_field, contract_field)
                    values[new_field] = getattr(deal, old_field)
                    values[old_field] = None
                listing = new_listing
    for name in ("contract_price", "listed_at"):
        if name not in changes:
            continue
        own = (name == "listed_at") == listing
        if own:
            values[name] = changes[name]
        elif changes[name] is not None:
            problems[name] = NOT_ALLOWED
    for name in ("projected_fee", "under_contract_on", "buyer_price", "revenue"):
        if name in changes:
            values[name] = changes[name]
    if problems:
        raise DealEditInvalid(problems)
    return values


def _apply(row, values):
    """Set ``values`` on ``row``; returns ({label: {old, new}}, [columns]) for what actually changed."""
    diff, columns = {}, []
    for name, value in values.items():
        column = "deal_type_id" if name == "deal_type" else name
        old, new = getattr(row, column), getattr(value, "pk", value)
        if old != new:
            diff[name] = {"old": _text(old), "new": _text(new)}
            setattr(row, column, new)
            columns.append(column)
    return diff, columns


def _write_deal(lead, actor, deal, diff, columns):
    if not diff:
        return False
    deal.version += 1
    deal.save(update_fields=[*columns, "version", "updated_at"])
    _event(lead, actor, c.DEAL_UPDATED, deal=str(deal.pk), changes=diff)
    return True


def _check_fields(changes, allowed):
    unknown = set(changes) - set(allowed)
    if unknown:
        raise AccessValidationError("unknown_field", f"Not editable: {', '.join(sorted(unknown))}.")


@retry_on_deadlock
def update_deal(actor, company_id, effective, lead_id, deal_id, expected_version, changes):
    """Edit the current Deal's ``DEAL_FIELDS`` (module notes). Returns ``Result``."""
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    _check_fields(changes, DEAL_FIELDS)
    with transaction.atomic():
        effective, _ = _reauthorize_gated(actor, company_id)
        lead = _lock_visible(actor, company_id, effective, lead_id)
        deals, current = _locked_current_deal(company_id, lead)
        if not any(d.pk == deal_id for d in deals):
            raise AccessValidationError("deal_not_found", "No such deal on this lead.")
        if current.pk != deal_id:
            raise AccessValidationError("deal_not_current", "Only the lead's current deal can be edited.")
        if current.version != expected_version:
            raise DealVersionConflict(current.version)
        diff, columns = _apply(current, _deal_plan(company_id, current, changes))
        return Result(lead, _write_deal(lead, actor, current, diff, columns))


@retry_on_deadlock
def update_acquisitions(actor, company_id, effective, lead_id, expected_version, deal_expected_version, changes):
    """
    The Acquisitions section's one Save (module notes): Lead-owned and Deal-owned fields together, in
    one transaction, or nothing at all. Returns ``Result`` (``changed`` if either record changed).
    """
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    _check_fields(changes, ACQUISITIONS_LEAD_FIELDS + ACQUISITIONS_DEAL_FIELDS)
    deal_changes = {k: v for k, v in changes.items() if k in ACQUISITIONS_DEAL_FIELDS}
    lead_changes = {k: v for k, v in changes.items() if k in ACQUISITIONS_LEAD_FIELDS}
    if deal_changes and deal_expected_version is None:
        raise AccessValidationError(
            "deal_expected_version_required", "Send deal_expected_version with deal fields.",
        )
    with transaction.atomic():
        effective, _ = _reauthorize_gated(actor, company_id)
        lead = _lock_visible(actor, company_id, effective, lead_id)
        if lead.version != expected_version:
            raise VersionConflict(lead.version)
        deal, deal_values = None, {}
        if deal_changes:
            _, deal = _locked_current_deal(company_id, lead)
            if deal is None:
                raise AccessValidationError("no_deal", "This lead has no deal.")
            if deal.version != deal_expected_version:
                raise DealVersionConflict(deal.version)
            deal_values = _deal_plan(company_id, deal, deal_changes)
        # Every check has passed: the writes.
        lead_diff, lead_columns = _apply(lead, lead_changes)
        if lead_diff:
            _save(lead, lead_columns)
            _event(lead, actor, c.LEAD_UPDATED, changes=lead_diff)
        deal_changed = False
        if deal is not None:
            diff, columns = _apply(deal, deal_values)
            deal_changed = _write_deal(lead, actor, deal, diff, columns)
        return Result(lead, bool(lead_diff) or deal_changed)
