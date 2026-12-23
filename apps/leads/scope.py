"""
Stage L1a: which leads a member may see. THE ONE PLACE that decides lead visibility.

Every read path (list, detail, search, filters, nested lead endpoints, activity, duplicate
reporting) starts from ``visible_leads`` or ``get_visible_lead``. Nothing else adds ownership
conditions, so changing the rule after LEO verification means changing this module only.

LEO (spec-confirmed): the ``leads.scope`` permission is "Every lead" or "Only their own leads"
(the registry's ``all`` / ``own``; a User defaults to own, Read Only and Admin to all).

OWN rule (implementation decision, NOT verified LEO behaviour): a lead is the member's own when
the member holds any seat on it, OR created it (``Lead.created_by``; ``CREATOR_IS_OWNER``). Being
the creator is attribution, not a seat: it never fills a seat or report credit. Other unassigned
leads stay hidden from own-scope members; whether LEO shows them (for example under Open
distribution, "for whoever claims them first") is a pending verification question, and
``INCLUDE_UNASSIGNED_FOR_OWN`` switches it.

Soft-deleted leads are never visible. Out-of-scope and deleted leads are reported exactly like
leads that do not exist (``lead_not_found``, 404), so nothing reveals that they exist.
"""

from django.db.models import Exists, OuterRef, Q

from apps.access.exceptions import AccessValidationError

from .models import Lead, LeadSeat

ALL, OWN = "all", "own"
SCOPE_CODE = "leads.scope"

# Whether own-scope members see the leads they created (approved; keeps a creator from making a
# lead they cannot open). Not verified LEO behaviour.
CREATOR_IS_OWNER = True
# Whether own-scope members also see leads with no seat holder at all. Off until LEO is verified.
INCLUDE_UNASSIGNED_FOR_OWN = False


def scope_of(effective):
    """``all`` or ``own`` from a member's EffectivePermissions."""
    return ALL if effective.allows(SCOPE_CODE, ALL) else OWN


def _own(membership_id):
    rule = Q(Exists(LeadSeat.objects.filter(lead_id=OuterRef("pk"), membership_id=membership_id)))
    if CREATOR_IS_OWNER:
        rule |= Q(created_by_id=membership_id)
    if INCLUDE_UNASSIGNED_FOR_OWN:
        rule |= ~Q(Exists(LeadSeat.objects.filter(lead_id=OuterRef("pk"))))
    return rule


def visible_leads(company_id, membership_id, scope):
    """The leads of ``company_id`` the member may see: never deleted ones, never another company's."""
    if scope not in (ALL, OWN):
        raise ValueError(f"Unknown lead scope {scope!r}")
    leads = Lead.objects.filter(company_id=company_id, deleted_at__isnull=True)
    return leads if scope == ALL else leads.filter(_own(membership_id))


def get_visible_lead(company_id, membership_id, scope, lead_id, prepare=None):
    """
    The lead, or ``lead_not_found`` (also for out-of-scope, deleted or another company's).
    ``prepare`` may add select_related / prefetch_related to the visible queryset, never filters.
    """
    base = visible_leads(company_id, membership_id, scope)
    if prepare is not None:
        base = prepare(base)
    lead = base.filter(pk=lead_id).first()
    if lead is None:
        raise AccessValidationError("lead_not_found", "No such lead.")
    return lead


def visible_ids(company_id, membership_id, scope, lead_ids):
    """The subset of ``lead_ids`` the member may see (one query)."""
    return set(visible_leads(company_id, membership_id, scope).filter(pk__in=list(lead_ids)).values_list("pk", flat=True))
