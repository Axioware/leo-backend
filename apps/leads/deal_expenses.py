"""
Stage D2.3b-2: a Deal's expenses (the Dispositions section) and the calculated Profit.

Evidence labels: [LEO] live LEO research, [PROP] clone decision, [INF] inference, [UNK] unknown.

[LEO] Each expense has a Category (ten values, the Add form defaults to Rehab), an Amount and an
optional Note. Each Deal lists its expenses with a total; each row has Edit and Delete. Expenses stay
editable on open, cancelled and closed Deals. No date, payee, paid status or attachment.

Operations (``leads.edit``, as the D2.3b-1 Deal edit; Read Only is refused). Each runs in ONE
transaction with the gated move's company-first lock order (``editing`` module notes):

  1. ``leads.edit`` from the request's effective permissions (no lock);
  2. the company row ``FOR SHARE`` (a suspended company is refused: ``company_suspended``); the actor
     is re-read and ``leads.edit`` re-resolved from the database (``not_authorized``);
  3. the lead row ``FOR NO KEY UPDATE`` (``lead_not_found`` when not visible);
  4. the lead's Deal rows ``FOR NO KEY UPDATE``; the Deal must be one of this lead's
     (``deal_not_found``) and its CURRENT Deal (``deal_not_current``, the D2.3b-1 rule) [PROP];
  5. edit / delete: the expense row ``FOR UPDATE``, which must belong to that Deal
     (``expense_not_found``), and its ``expected_version`` (``expense_version_conflict``, 409);
  6. the write.

Concurrency [PROP]: each expense has its own version, so two people editing different rows never
conflict; adding needs no version. Expense changes do not change the Deal's or the lead's version and
record no timeline event (expense activity is deferred).

Validation: ``category`` one of the ten keys (``invalid_request`` from the serializer; the service
refuses others with ``expense_invalid``); ``amount`` required, 0 or more, at most 12 digits before
and 2 after the decimal point; ``note`` optional, at most ``EXPENSE_NOTE_MAX`` characters.

Profit (``profit``) is calculated, never stored: ``revenue - sum(amount)``; null when Revenue is null,
so expenses alone never produce a Profit [LEO: Profit is Revenue minus total Expenses].

Closing costs and Commission percentages are a client-side calculation (amount = percentage x Buyer
Price; the Closing costs suggestion is 2% of the contract price). Only the resulting amount is
stored [LEO: no persisted percentage observed].
"""

from decimal import Decimal

from django.db import transaction

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock
from apps.deals.models import EXPENSE_CATEGORY_KEYS, EXPENSE_NOTE_MAX, DEFAULT_EXPENSE_CATEGORY, Expense

from .deal_editing import _locked_current_deal
from .editing import EDIT, _lock_visible, _reauthorize_gated

EXPENSE_FIELDS = ("category", "amount", "note")


class ExpenseVersionConflict(AccessValidationError):
    def __init__(self, current):
        super().__init__("expense_version_conflict", "The expense was changed by someone else. Reload it and try again.")
        self.current = current


def expenses_total(expenses):
    """The sum of the amounts (``Decimal('0.00')`` with no expense)."""
    return sum((e.amount for e in expenses), Decimal("0.00"))


def profit(revenue, expenses):
    """Revenue minus the total expenses; None without a Revenue (module notes)."""
    if revenue is None:
        return None
    return revenue - expenses_total(expenses)


def _validate(values):
    if "category" in values and values["category"] not in EXPENSE_CATEGORY_KEYS:
        raise AccessValidationError("expense_invalid", "Unknown expense category.")
    if "amount" in values and (values["amount"] is None or values["amount"] < 0):
        raise AccessValidationError("expense_invalid", "The amount must be 0 or more.")
    if "note" in values and len(values["note"] or "") > EXPENSE_NOTE_MAX:
        raise AccessValidationError("expense_invalid", f"The note is longer than {EXPENSE_NOTE_MAX} characters.")


def _check_fields(values):
    unknown = set(values) - set(EXPENSE_FIELDS)
    if unknown:
        raise AccessValidationError("unknown_field", f"Not editable: {', '.join(sorted(unknown))}.")


def _locked_deal(actor, company_id, lead_id, deal_id):
    """Steps 2 to 4 (module notes): the current Deal ``deal_id`` of the lead, locked."""
    effective, _ = _reauthorize_gated(actor, company_id)
    lead = _lock_visible(actor, company_id, effective, lead_id)
    deals, current = _locked_current_deal(company_id, lead)
    if not any(d.pk == deal_id for d in deals):
        raise AccessValidationError("deal_not_found", "No such deal on this lead.")
    if current.pk != deal_id:
        raise AccessValidationError("deal_not_current", "Only the lead's current deal can be changed.")
    return lead, current


def _locked_expense(company_id, deal, expense_id, expected_version):
    expense = Expense.objects.select_for_update().filter(company_id=company_id, deal_id=deal.pk, pk=expense_id).first()
    if expense is None:
        raise AccessValidationError("expense_not_found", "No such expense on this deal.")
    if expense.version != expected_version:
        raise ExpenseVersionConflict(expense.version)
    return expense


def _permitted(effective):
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")


@retry_on_deadlock
def add_expense(actor, company_id, effective, lead_id, deal_id, values):
    """Add an expense to the lead's current Deal. ``values``: amount, optional category (Rehab) and note."""
    _permitted(effective)
    _check_fields(values)
    values = {"category": DEFAULT_EXPENSE_CATEGORY, "note": "", **values}
    if "amount" not in values:
        raise AccessValidationError("expense_invalid", "The amount is required.")
    values["note"] = values["note"] or ""
    _validate(values)
    with transaction.atomic():
        _, deal = _locked_deal(actor, company_id, lead_id, deal_id)
        return Expense.objects.create(company_id=company_id, deal=deal, **values)


@retry_on_deadlock
def update_expense(actor, company_id, effective, lead_id, deal_id, expense_id, expected_version, changes):
    """Change an expense's category, amount and / or note. Returns (expense, changed)."""
    _permitted(effective)
    _check_fields(changes)
    if "note" in changes:
        changes = {**changes, "note": changes["note"] or ""}
    _validate(changes)
    with transaction.atomic():
        _, deal = _locked_deal(actor, company_id, lead_id, deal_id)
        expense = _locked_expense(company_id, deal, expense_id, expected_version)
        columns = [name for name, value in changes.items() if getattr(expense, name) != value]
        if not columns:
            return expense, False
        for name in columns:
            setattr(expense, name, changes[name])
        expense.version += 1
        expense.save(update_fields=[*columns, "version", "updated_at"])
        return expense, True


@retry_on_deadlock
def delete_expense(actor, company_id, effective, lead_id, deal_id, expense_id, expected_version):
    """Delete an expense [LEO: each row has Delete]."""
    _permitted(effective)
    with transaction.atomic():
        _, deal = _locked_deal(actor, company_id, lead_id, deal_id)
        expense = _locked_expense(company_id, deal, expense_id, expected_version)
        expense.delete()
