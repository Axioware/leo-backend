"""
Stage L1a: creating a lead (LEO "New lead"), with LEO's duplicate-phone flow.

LEO (spec-confirmed): "New lead: only first name is required; phone, email, address, vendor and
assignee are optional. A duplicate phone offers to open the deal or add a second property." The
clone's form adds last name, city/state/ZIP and asking price.

``create_lead`` does everything in ONE transaction: the lead, its seller contact with phone and
email, its property, the links, the first stage-history row, the optional Sales seat and the
activity events. Nothing is half-created.

DUPLICATES. When the phone normalises (``contacts.phones``) and a non-deleted lead of the company
already has a contact with that number, nothing is created and ``DuplicatePhone`` reports the
duplicates the actor may see (``scope``). The two documented choices then are:

  * open the existing lead: a client action (GET the lead); no write;
  * add another property: call again with ``on_duplicate="add_property"`` and ``duplicate_lead``:
    the address becomes a new property of THAT lead (``leads.edit`` and visibility required, and
    the lead must really have the number), nothing else is created.

No "create anyway" exists: LEO evidence shows none. A duplicate the actor cannot see is reported
without any detail (``duplicates`` is empty); the actor cannot open it or add to it (a pending LEO
verification question). Numbers that do not normalise (extensions, incomplete) are never matched.

CONCURRENCY. The first statement locks the company's ``LeadCounter`` row (FOR UPDATE): two
creations for one company run one after the other, so the second sees the first's committed phone
and reports the duplicate instead of creating a second lead. Every writer that can attach a phone
to a lead must take this lock first. ``@retry_on_deadlock`` reruns the whole transaction.
Company suspension is refused when the request's tenant is resolved; a suspension committed while
a creation waits for the lock is not re-checked (accepted, as before Stage L1a for reads).
"""

from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock
from apps.contacts.models import Contact, ContactPoint
from apps.contacts.phones import normalize_phone
from apps.pipelines.defaults import INTAKE_BOARD_KEY, INTAKE_STAGE_KEY
from apps.pipelines.models import Stage

from . import constants as c
from . import scope, seats
from .models import (
    Lead,
    LeadContact,
    LeadCounter,
    LeadEvent,
    LeadProperty,
    LeadSeat,
    LeadStageHistory,
    Property,
)

ADD_PROPERTY = "add_property"
ADDRESS_FIELDS = ("street_address", "city", "state", "postal_code")


class DuplicatePhone(AccessValidationError):
    """Nothing was created: the phone is already on a lead. ``duplicates``: the ones the actor may see."""

    def __init__(self, duplicates):
        super().__init__("duplicate_phone", "A lead with this phone number already exists.")
        self.duplicates = duplicates


@dataclass
class NewLead:
    first_name: str
    last_name: str = ""
    phone: str = ""
    email: str = ""
    street_address: str = ""
    city: str = ""
    state: str = ""
    postal_code: str = ""
    vendor: object = None  # a Vendor of the company, already scoped by the caller
    assign_to: object = None  # a membership id
    asking_price: Decimal | None = None
    on_duplicate: str | None = None
    duplicate_lead: object = None  # a lead id
    address: dict = field(init=False)

    def __post_init__(self):
        self.address = {f: getattr(self, f) for f in ADDRESS_FIELDS}


@dataclass(frozen=True)
class Created:
    lead: Lead
    added_property: Property | None = None  # set when the add-property choice was taken


def _lock_counter(company_id):
    LeadCounter.objects.bulk_create([LeadCounter(company_id=company_id)], ignore_conflicts=True)
    return LeadCounter.objects.select_for_update().get(company_id=company_id)


def duplicate_lead_ids(company_id, normalized_phone):
    """Ids of the company's non-deleted leads that have a contact with this normalised phone."""
    contacts = ContactPoint.objects.filter(
        company_id=company_id, kind=ContactPoint.Kind.PHONE, normalized_value=normalized_phone,
    ).values("contact_id")
    return list(
        LeadContact.objects.filter(
            company_id=company_id, contact_id__in=contacts, lead__deleted_at__isnull=True,
        ).order_by("lead__number").values_list("lead_id", flat=True).distinct()
    )


def _event(lead, actor, kind, **data):
    event = LeadEvent(company_id=lead.company_id, lead=lead, kind=kind, data=data)
    event.set_actor(actor)
    event.save()
    return event


def _new_property(company_id, address):
    return Property.objects.create(company_id=company_id, **address)


@retry_on_deadlock
def create_lead(actor, company_id, effective, new):
    """
    A new lead from ``new`` (NewLead), or the add-property choice of a duplicate. Returns Created.
    The view has checked ``leads.create``; everything else is checked here.
    """
    with transaction.atomic():
        counter = _lock_counter(company_id)
        phone = normalize_phone(new.phone)
        if new.on_duplicate == ADD_PROPERTY:
            return _add_property(actor, company_id, effective, new, phone)
        if phone is not None:
            duplicates = duplicate_lead_ids(company_id, phone)
            if duplicates:
                raise DuplicatePhone(_visible_duplicates(actor, company_id, effective, duplicates))

        stage = (
            Stage.objects.select_related("board")
            .filter(company_id=company_id, board__key=INTAKE_BOARD_KEY, key=INTAKE_STAGE_KEY)
            .first()
        )
        if stage is None:
            raise AccessValidationError("intake_stage_missing", "The company has no New Leads stage to receive leads.")
        holder = None
        if new.assign_to is not None:
            seats.authorize(None, effective, role=c.SALES, context=seats.AT_CREATION)
            holder = seats.seat_holder(company_id, new.assign_to)
        vendor = new.vendor
        if vendor is not None and not vendor.is_active:
            raise AccessValidationError("vendor_inactive", "This vendor is deactivated.")

        now = timezone.now()
        number = counter.next_number
        LeadCounter.objects.filter(company_id=company_id).update(next_number=F("next_number") + 1)
        lead = Lead.objects.create(
            company_id=company_id, number=number, board=stage.board, stage=stage, stage_entered_at=now,
            vendor=vendor, channel_id=vendor.channel_id if vendor else None, asking_price=new.asking_price,
            created_by_id=actor.membership_id,
        )
        contact = Contact.objects.create(
            company_id=company_id, kind=Contact.Kind.SELLER, first_name=new.first_name, last_name=new.last_name,
        )
        for kind, value in ((ContactPoint.Kind.PHONE, new.phone), (ContactPoint.Kind.EMAIL, new.email)):
            if value:
                ContactPoint.objects.create(company_id=company_id, contact=contact, kind=kind, value=value, is_primary=True)
        LeadContact.objects.create(company_id=company_id, lead=lead, contact=contact, role=c.SELLER, is_primary=True)
        prop = None
        if any(new.address.values()):
            prop = _new_property(company_id, new.address)
            LeadProperty.objects.create(company_id=company_id, lead=lead, property=prop, is_primary=True)
        history = LeadStageHistory(company_id=company_id, lead=lead, board=stage.board, to_stage=stage)
        history.set_actor(actor)
        history.save()
        _event(lead, actor, c.LEAD_CREATED, number=number, board=str(stage.board_id), stage=str(stage.pk),
               vendor=str(vendor.pk) if vendor else None)
        if holder is not None:
            LeadSeat.objects.create(company_id=company_id, lead=lead, role=c.SALES, membership=holder)
            _event(lead, actor, c.SEAT_ASSIGNED, role=c.SALES, membership=str(holder.pk), previous=None)
        _refuse_if_inaccessible(actor, company_id, effective, lead)
        return Created(lead=lead)


def _refuse_if_inaccessible(actor, company_id, effective, lead):
    """
    The safety net: a member never creates a lead they cannot open. Asked of the scope service
    itself (so it holds whatever the own rule becomes); raising here rolls back the whole
    transaction: lead, contact, points, property, links, history, events and the counter.
    """
    if actor.membership_id is None:
        return
    if lead.pk not in scope.visible_ids(company_id, actor.membership_id, scope.scope_of(effective), [lead.pk]):
        raise AccessValidationError(
            "lead_would_be_inaccessible", "You would not be able to see this lead. Assign it to yourself or someone else.",
        )


def _visible_duplicates(actor, company_id, effective, lead_ids):
    if actor.membership_id is None:
        return list(lead_ids)
    visible = scope.visible_ids(company_id, actor.membership_id, scope.scope_of(effective), lead_ids)
    return [lead_id for lead_id in lead_ids if lead_id in visible]


def _add_property(actor, company_id, effective, new, phone):
    if not effective.allows("leads.edit"):
        raise AccessDenied("not_authorized", "You cannot add a property to a lead.")
    if new.duplicate_lead is None:
        raise AccessValidationError("invalid_request", "duplicate_lead is required with on_duplicate.")
    lead = scope.get_visible_lead(company_id, actor.membership_id, scope.scope_of(effective), new.duplicate_lead)
    if phone is None or lead.pk not in duplicate_lead_ids(company_id, phone):
        raise AccessValidationError("not_a_duplicate", "That lead does not have this phone number.")
    if not new.street_address:
        raise AccessValidationError("address_required", "A street address is needed to add a property.")
    position = LeadProperty.objects.filter(lead=lead).count()
    prop = _new_property(company_id, new.address)
    LeadProperty.objects.create(
        company_id=company_id, lead=lead, property=prop, position=position,
        is_primary=not LeadProperty.objects.filter(lead=lead, is_primary=True).exists(),
    )
    Lead.objects.filter(pk=lead.pk).update(version=F("version") + 1, updated_at=timezone.now())
    _event(lead, actor, c.PROPERTY_ADDED, property=str(prop.pk), via="duplicate_phone")
    lead.refresh_from_db()
    return Created(lead=lead, added_property=prop)
