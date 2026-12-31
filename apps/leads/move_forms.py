"""
Stage D2.2c-1: the move-form definitions, read only (GET move-forms/).

For every gate in ``gates.ALL_GATES``: whether the move service accepts moves through it
(``supported``, from ``Gate.supported``), the 409 code it refuses them with while it does not, and
its form definition where one is published (fields, requiredness, options). READING A DEFINITION
NEVER MEANS THE GATE IS PASSABLE: ``gates`` stays the authority. Since D2.2c-2 Phase 2, cold, dead
and cancelled are supported (``refusal_code`` null): the move service accepts a move through them
WITH this form (``move_gates`` validates it with the same rules) and answers ``move_form_required``
without it. Every other gate is still unsupported and refused.

Evidence labels: [LEO] direct live observation, [DOC] the supplied specification, [CODE] current
backend, [INF] inferred, [UNK] unknown.

Requiredness is one of ``yes`` | ``no`` | ``unknown`` | ``conditional`` (D2.2c-1a, live research):

  cold      reason     yes          [LEO] required. No note field [LEO].
  dead      reason     yes          [LEO] required
            note       no           [LEO] optional
  cancelled category   yes          [LEO] required
            reason     conditional  required when the chosen category's option has
                                    ``requires_reason``; otherwise no. [LEO] required except for
                                    Title Issues, which has no reasons. ``requires_reason`` is true
                                    when the category has at least one enabled reason [INF: the
                                    clone's general form of "except Title Issues"; it is not keyed
                                    on the Title Issues key].
            note       conditional  required when the chosen reason's option has ``requires_note``
                                    ("Other" [DOC] [LEO]); otherwise no: optional for every other
                                    reason and for Title Issues [LEO].

Only requiredness is published. Validation messages and where LEO shows them are unknown [UNK]
and are not invented.

  under_contract (D2.2c-3: H1 the deal type, H3 the rest; the gate is supported since H3, and only a
  lead coming from a Sales board meets it, ``gates.HANDOFF_ORIGIN_KINDS``)
            deal_type  yes          [LEO] the deal-type list; [OWNER] required. Options: the company's
                                    enabled, not removed deal types, in position order, each with
                                    ``position`` and the two variant flags ``contract_fields`` /
                                    ``listing_fields`` (from the type's STABLE key: Retail Listing).
            contract_price          yes, applies when the deal type has ``contract_fields``
            listed_at               yes, applies when the deal type has ``listing_fields``
            projected_fee           yes
            scheduled_closing_date  no
            contract_sent_on        no, applies when ``contract_fields``
            listing_agreement_sent_on  no, applies when ``listing_fields``
            dispo      conditional  required when the deal type has ``contract_fields``, otherwise no
                                    [OWNER: optional for Retail Listing]
            tc         yes
            note       no
    ``applies_when`` {field, option_flag}: the field belongs to the form only while the chosen option
    of ``field`` has ``option_flag``; sent otherwise it is refused (``not_allowed``). Member fields
    (``dispo``, ``tc``) offer the members the server would accept: active members of the company with
    an active account, not Read Only, with the seat's active job role (Operations / TC), ordered by
    name [PROP: published so the form is usable; every active member can already see teammates' names
    and job roles]. A seat already held by someone else is refused at submission (``seat_already_held``).
    ``default`` (H5) on every field: null, except on ``dispo`` / ``tc``, where it is the company's
    default member (``apps.deal_settings.handoff``) when that member is one of the field's options,
    i.e. still eligible; an absent or ineligible default is null [OWNER]. It is only a preselection:
    the submitted holders are validated as before, and Dispo stays optional for Retail Listing.

Published without a form (``form`` is null): the pre-operation
hold (no setting is modelled; the prompt is unobserved [UNK]) and comping / offer_ready /
offers_made (future scope [LEO]).

Never published: campaign or bot controls (approved: hidden until Automations exists); field
labels and validation messages (LEO's wording is unknown [UNK]); disabled cancellation categories
and reasons (LEO's Disable [DOC] [LEO]). Cold and dead reasons have no Disable in LEO [LEO];
``MoveReason.is_enabled`` is an internal column nothing sets (see ``apps.deal_settings.models``).
"""

from apps.accounts.models import CompanyMembership
from apps.deal_settings import deal_types as dt
from apps.deal_settings import handoff as handoff_defaults
from apps.deal_settings.models import CancellationCategory, CancellationReason, DealType, MoveReason

from . import gates, move_gates, seats

YES, NO, UNKNOWN, CONDITIONAL = "yes", "no", "unknown", "conditional"
CHOICE, TEXT, DECIMAL, DATE, MEMBER = "choice", "text", "decimal", "date", "member"
FIELD_TYPES = (CHOICE, TEXT, DECIMAL, DATE, MEMBER)
CONTRACT_FIELDS, LISTING_FIELDS = "contract_fields", "listing_fields"


def _field(name, type_, required, *, options=None, depends_on=None, required_when=None, otherwise=None,
           applies_when=None, default=None):
    return {
        "name": name, "type": type_, "required": required, "required_when": required_when,
        "otherwise_required": otherwise, "depends_on": depends_on, "options": options, "applies_when": applies_when,
        "default": default,
    }


def _default(stored_id, options):
    """The company's default for a member field (H5) if it is one of the offered (eligible) members, else None."""
    return stored_id if stored_id is not None and any(o["id"] == stored_id for o in options) else None


def _when(flag):
    return {"field": "deal_type", "option_flag": flag}


def _option(row, *, parent_id=None, requires_note=False, requires_reason=False):
    return {
        "id": row.pk, "key": row.key, "label": row.label, "parent_id": parent_id,
        "requires_note": requires_note, "requires_reason": requires_reason,
    }


def _reasons(company_id, kind):
    rows = MoveReason.objects.filter(company_id=company_id, kind=kind, is_enabled=True).order_by("position", "label", "key")
    return [_option(r) for r in rows]


def _deal_types(company_id):
    rows = DealType.objects.filter(company_id=company_id, is_enabled=True, removed_at__isnull=True).order_by(
        "position", "label", "key",
    )
    return [
        {**_option(r), "position": r.position, CONTRACT_FIELDS: r.key not in dt.LISTING_KEYS,
         LISTING_FIELDS: r.key in dt.LISTING_KEYS}
        for r in rows
    ]


def _members(company_id, seat_role):
    """The members ``seats.handoff_holder`` would accept for ``seat_role``, by name. One query."""
    rows = (
        CompanyMembership.objects.filter(
            company_id=company_id, status=CompanyMembership.Status.ACTIVE, user__is_active=True,
            job_role_assignments__company_id=company_id,
            job_role_assignments__job_role__slug=seats.HANDOFF_JOB_ROLES[seat_role],
            job_role_assignments__job_role__is_active=True,
        )
        .exclude(access_level=CompanyMembership.AccessLevel.READ_ONLY)
        .select_related("user").order_by("user__first_name", "user__last_name", "id").distinct()
    )
    return [
        {"id": m.pk, "key": str(m.pk), "label": m.user.get_full_name() or m.user.email, "parent_id": None,
         "requires_note": False, "requires_reason": False}
        for m in rows
    ]


def _cancellation(company_id):
    categories = list(
        CancellationCategory.objects.filter(company_id=company_id, is_enabled=True).order_by("position", "label", "key")
    )
    reasons = CancellationReason.objects.filter(
        company_id=company_id, is_enabled=True, category__in=categories,
    ).order_by("category__position", "category__label", "category__key", "position", "label", "key")
    reasons = list(reasons)
    with_reasons = {r.category_id for r in reasons}
    return (
        [_option(c, requires_reason=c.pk in with_reasons) for c in categories],
        [_option(r, parent_id=r.category_id, requires_note=r.requires_note) for r in reasons],
    )


def _forms(company_id):
    categories, cancellation_reasons = _cancellation(company_id)
    dispo_options = _members(company_id, move_gates.HANDOFF_SEAT_FIELDS["dispo"])
    tc_options = _members(company_id, move_gates.HANDOFF_SEAT_FIELDS["tc"])
    defaults = handoff_defaults.stored(company_id)
    return {
        gates.UNDER_CONTRACT.key: [
            _field("deal_type", CHOICE, YES, options=_deal_types(company_id)),
            _field("contract_price", DECIMAL, YES, applies_when=_when(CONTRACT_FIELDS)),
            _field("listed_at", DECIMAL, YES, applies_when=_when(LISTING_FIELDS)),
            _field("projected_fee", DECIMAL, YES),
            _field("scheduled_closing_date", DATE, NO),
            _field("contract_sent_on", DATE, NO, applies_when=_when(CONTRACT_FIELDS)),
            _field("listing_agreement_sent_on", DATE, NO, applies_when=_when(LISTING_FIELDS)),
            _field("dispo", MEMBER, CONDITIONAL, options=dispo_options,
                   required_when=_when(CONTRACT_FIELDS), otherwise=NO,
                   default=_default(defaults["dispo"], dispo_options)),
            _field("tc", MEMBER, YES, options=tc_options, default=_default(defaults["tc"], tc_options)),
            _field("note", TEXT, NO),
        ],
        gates.COLD.key: [
            _field("reason", CHOICE, YES, options=_reasons(company_id, MoveReason.Kind.COLD)),
        ],
        gates.DEAD.key: [
            _field("reason", CHOICE, YES, options=_reasons(company_id, MoveReason.Kind.DEAD)),
            _field("note", TEXT, NO),
        ],
        gates.CANCELLED.key: [
            _field("category", CHOICE, YES, options=categories),
            _field("reason", CHOICE, CONDITIONAL, options=cancellation_reasons, depends_on="category",
                   required_when={"field": "category", "option_flag": "requires_reason"}, otherwise=NO),
            _field("note", TEXT, CONDITIONAL, required_when={"field": "reason", "option_flag": "requires_note"},
                   otherwise=NO),
        ],
    }


def definitions(company_id):
    """Every gate's definition, in ``gates.ALL_GATES`` order. Eight queries (H5: + the hand-off defaults row)."""
    forms = _forms(company_id)
    return {
        "gates": [
            {
                "key": gate.key,
                "supported": gate.supported,
                "refusal_code": None if gate.supported else gates.refusal_code(gate),
                "form": {"fields": forms[gate.key]} if gate.key in forms else None,
            }
            for gate in gates.ALL_GATES
        ]
    }


def hint(gate):
    """A board gate hint: informational only (the move service decides). None when ungated."""
    return None if gate is None else {"key": gate.key, "supported": gate.supported}
