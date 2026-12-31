"""
Stage D2.2c-3 H5: the company's hand-off defaults (LEO "Settings, Deals"): one default Dispo and
one default TC, which the Under Contract hand-off form preselects.

Evidence labels: [OWNER] approved decision, [CODE] current backend, [INF] inferred, [PROP] clone
decision, [UNK] unknown.

  [OWNER] one default Dispo (the ``operations`` seat) and one default TC (the ``tc`` seat) per
  company; the settings API sits under ``settings.deals``; the form preselects VALID defaults; a
  default is valid only while its member is eligible for the seat; member removal clears it.

Eligibility is the hand-off's own (``apps.leads.seats.handoff_holder``, H2), read live, never
copied: an ACTIVE membership of this company, an active account, not Read Only, holding the
seat's ACTIVE job role (Operations / TC). A stored default whose member stopped being eligible
(job role taken away or deactivated, account disabled, demoted to Read Only, removed through the
Django admin) is not deleted: it is IGNORED. The move form shows ``default: null`` for it, and the
settings read flags it ``eligible: false`` so an Admin can see and replace it. [OWNER: "ignored or
cleared safely".] The removal flow (``apps.members.removal``) clears it.

Writing (``update_defaults``), in ONE transaction, company first like every company-scoped writer:

  1. the company row ``FOR NO KEY UPDATE``; a suspended company is refused (``company_suspended``);
  2. the actor re-read under that lock: an ACTIVE membership of an active account of this company
     whose permissions, read now, allow ``settings.deals`` (else ``not_authorized``);
  3. each submitted member (in a fixed order) checked with ``handoff_holder(lock=True)``: its row
     held ``FOR SHARE``. Problems are reported together, per field: ``seat_holder_not_found``
     (unknown, other company, not active, account disabled), ``seat_holder_read_only``,
     ``seat_holder_ineligible`` (no active Operations / TC job role);
  4. the company's row locked (or created) and written; an unchanged value writes nothing.

Because job-role changes, access changes and removals all take the company row first, a default
checked in step 3 cannot lose its eligibility before this commits, and a removal waiting on the
company row sees the new default (its preview version changes: ``stale_removal_plan``).

The default is never used to fill a seat by itself: the hand-off still requires the holders to be
SUBMITTED and validates them with the H2/H3 rules, unchanged.
"""

from django.db import transaction
from django.utils import timezone

from apps.access import resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.accounts.models import Company, CompanyMembership
from apps.common.retry import retry_on_deadlock
from apps.leads import constants as c
from apps.leads import seats

from .models import HandoffDefaults

MANAGE = "settings.deals"
FIELDS = {"dispo": c.OPERATIONS, "tc": c.TC}  # form-facing name -> seat role (as the hand-off form)


class HandoffDefaultsInvalid(AccessValidationError):
    """One or more submitted defaults were refused. ``fields``: {name: [{"code": ...}]}."""

    def __init__(self, problems):
        super().__init__("handoff_defaults_invalid", "One or more defaults cannot be used.")
        self.fields = {name: [{"code": code}] for name, code in sorted(problems.items())}


def stored(company_id):
    """The stored default membership ids, ``{"dispo": id | None, "tc": id | None}``. One query."""
    row = HandoffDefaults.objects.filter(company_id=company_id).values_list("dispo_id", "tc_id").first()
    dispo, tc = row if row is not None else (None, None)
    return {"dispo": dispo, "tc": tc}


def problem_of(company_id, name, membership_id, *, lock=False):
    """None if ``membership_id`` may be the default for ``name``, else the refusal code."""
    try:
        seats.handoff_holder(company_id, FIELDS[name], membership_id, lock=lock)
    except AccessValidationError as error:
        return error.code
    return None


def settings_of(company_id):
    """
    What ``GET settings/deals/handoff-defaults/`` returns: per field the stored member (id, label,
    ``eligible``) or None. At most five queries (the row, then one member read and one
    eligibility check per stored default).
    """
    ids = stored(company_id)
    members = {
        m.pk: m for m in CompanyMembership.objects.select_related("user").filter(pk__in=[i for i in ids.values() if i])
    } if any(ids.values()) else {}
    out = {}
    for name in FIELDS:
        member = members.get(ids[name])
        out[name] = None if member is None else {
            "id": member.pk,
            "label": member.user.get_full_name() or member.user.email,
            "eligible": problem_of(company_id, name, member.pk) is None,
        }
    return out


def _reauthorize(actor, company_id):
    """Steps 1 and 2 (module notes). Call inside ``transaction.atomic()``."""
    company = Company.objects.select_for_update(no_key=True).filter(pk=company_id).first()
    if company is None:
        raise AccessDenied("not_authorized", "You cannot change the deal settings.")
    if company.status == Company.Status.SUSPENDED:
        raise AccessDenied("company_suspended", "This company is suspended.")
    membership = (
        CompanyMembership.objects.filter(
            pk=actor.membership_id, company_id=company_id,
            status=CompanyMembership.Status.ACTIVE, user__is_active=True,
        ).first()
        if actor.membership_id is not None else None
    )
    fresh = resolver.get_effective(membership) if membership is not None else None
    if fresh is None or not fresh.allows(MANAGE):
        raise AccessDenied("not_authorized", "You cannot change the deal settings.")


@retry_on_deadlock
def update_defaults(actor, company_id, effective, changes):
    """
    Set or clear the company's defaults. ``changes`` holds any of ``dispo`` / ``tc``: a membership
    id, or None to clear. Returns the stored ids. Raises AccessDenied / HandoffDefaultsInvalid.
    """
    if not effective.allows(MANAGE):
        raise AccessDenied("not_authorized", "You cannot change the deal settings.")
    unknown = set(changes) - set(FIELDS)
    if unknown:
        raise AccessValidationError("unknown_field", f"Unknown field: {sorted(unknown)[0]}.")
    with transaction.atomic():
        _reauthorize(actor, company_id)
        problems = {}
        for name in sorted(changes):
            if changes[name] is not None:
                code = problem_of(company_id, name, changes[name], lock=True)
                if code:
                    problems[name] = code
        if problems:
            raise HandoffDefaultsInvalid(problems)
        row = HandoffDefaults.objects.select_for_update().filter(company_id=company_id).first()
        if row is None:
            if not any(value is not None for value in changes.values()):
                return stored(company_id)  # clearing absent defaults: nothing to write
            row = HandoffDefaults(company_id=company_id)
        changed = [name for name in FIELDS if name in changes and getattr(row, f"{name}_id") != changes[name]]
        for name in changed:
            setattr(row, f"{name}_id", changes[name])
        if row._state.adding:
            row.save()
        elif changed:
            row.save(update_fields=[*changed, "updated_at"])
        return {name: getattr(row, f"{name}_id") for name in FIELDS}


def roles_held_by(company_id, membership_id):
    """The defaults ``membership_id`` is configured as, e.g. ``["dispo", "tc"]`` (sorted). One query."""
    ids = stored(company_id)
    return sorted(name for name, value in ids.items() if value is not None and value == membership_id)


def clear_member(company_id, membership_id, names):
    """
    Clear the defaults ``names`` (from ``roles_held_by``, read under the same company lock) of
    ``company_id`` where they still name ``membership_id`` (member removal). The caller holds the
    company row lock, so nothing changed them since. Returns the cleared field names (sorted).
    One write per name; none when the member is nobody's default.
    """
    now = timezone.now()
    rows = HandoffDefaults.objects.filter(company_id=company_id)
    cleared = []
    if "dispo" in names and rows.filter(dispo_id=membership_id).update(dispo=None, updated_at=now):
        cleared.append("dispo")
    if "tc" in names and rows.filter(tc_id=membership_id).update(tc=None, updated_at=now):
        cleared.append("tc")
    return cleared
