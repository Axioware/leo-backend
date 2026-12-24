"""
Stage L1b-4a.1: the people on a deal (``LeadContact``) and the shared person (``Contact``).

Two layers, kept apart (LEO observed; Leo Chat):
  - deal level (this deal only): role, side, label, primary, order; adding / removing a person.
    These are part of the lead card: they need ``expected_version`` and increment the lead's
    ``version``, like L1b-1 edits and L1b-2 seats;
  - person level (shared by every deal the person is on): names, organisation, notes, kind. These
    need ``expected_contact_version`` and increment ``Contact.version`` only; no linked lead's version
    changes (otherwise one edit would make every linked deal stale).

Authorization: every write needs ``leads.edit`` (so Read Only members cannot) and a lead the member
may see (``scope``; out of scope / deleted / another company's = ``lead_not_found``).
The person is edited THROUGH a visible deal it is on (``leads/{lead}/contacts/{link}/person/``):
LEO lets a member restricted to their own leads edit a shared person even when that person is on
other deals the member cannot see (Leo Chat; approved parity decision). Safeguards: the link must
belong to that visible lead (else ``contact_link_not_found``); responses carry the person and this
deal's links only, never the person's other deals or how many there are; the person-level event is
written on the entry deal only (Leo Chat: name / email / company / notes edits create no note on
every deal), so nothing is written to a deal the member cannot see.

Primary contact (approved decisions):
  - at most one per deal (database: partial unique index); on a deal that has contacts, exactly one
    is kept by these services: the primary cannot be removed or "un-primaried", only replaced;
  - a person added with role ``seller`` to a deal that has no primary becomes primary automatically
    ("the first seller contact is primary"); other roles are never made primary automatically;
  - any role may be made primary (PATCH ``is_primary: true``); the swap never changes a role; the
    former primary may then be removed (implementation decision based on the observed UI: Leo Chat
    contradicted itself on whether a former seller of record can be removed);
  - legacy deals that have contacts but no primary are left as they are: nothing is invented. A
    member chooses one explicitly (or adds a seller, per the rule above).

A person cannot be on one deal twice (one role per person per deal; ``contact_already_on_lead``).
Removing a person from a deal deletes the link only; the person, their numbers and their history stay.

Locking (one transaction each; any refusal raises before the first write):
  - deal-level writes: the LEAD row (``editing._locked``: permission, visibility, then version),
    then the link row(s) FOR NO KEY UPDATE. For a primary swap, the old primary is cleared before the
    new one is set (the partial unique index is not deferrable);
  - person writes: the LINK row FOR SHARE (a concurrent removal of that link waits for, or wins
    against, the edit: either way the person is never edited through a link that no longer exists),
    then the CONTACT row FOR NO KEY UPDATE, then the version check. The lead row is not locked, so
    person edits never wait for edits of the deal card; the event insert only needs the lead's key.
  Nothing locks a contact before a lead or a link, and access changes / member removal (company row
  first) never lock leads, links or contacts, so these orders form no cycle with the existing ones
  (L1a: counter -> lead; L1b-1/2/3: lead -> note / company). No phone is written here, so no
  ``LeadCounter`` lock is taken (phones arrive in L1b-4a.2, which must take it first).

Events (append-only ``LeadEvent``; identifiers and vocabulary values only, never a name, label text
or note text):
  contact_added {link, contact, role, side, is_primary, new_person}
  contact_link_updated {link, contact, changes: {role|side: {old, new}}, label_changed}
  primary_contact_changed {link, contact, previous_link, previous_contact}
  contact_removed {link, contact, role}
  contact_updated {link, contact, fields: [...]}   (on the entry deal only)
"""

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Max

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock
from apps.contacts.models import COMPANY_ONLY_KINDS, Contact, ContactKind

from . import constants as c
from . import scope
from .editing import EDIT, _event, _locked, _save
from .models import LeadContact
from .seats import _share_lock

LINK_FIELDS = ("role", "side", "label", "is_primary")
PERSON_FIELDS = ("first_name", "last_name", "company_name", "notes", "kind")

# The person kind a new person gets from the role they are added with, unless a kind is sent
# (implementation decision: Seller Contacts roles -> seller; Operation Database roles -> that kind).
KIND_FOR_ROLE = {
    c.SELLER: ContactKind.SELLER, c.FAMILY: ContactKind.SELLER, c.REALTOR: ContactKind.REALTOR,
    c.TITLE: ContactKind.TITLE_COMPANY, c.BUYER: ContactKind.BUYER, c.ATTORNEY: ContactKind.ATTORNEY,
    c.PHOTOGRAPHER: ContactKind.PHOTOGRAPHER, c.REPAIRS: ContactKind.REPAIRS, c.JV: ContactKind.JV,
    c.OTHER: ContactKind.OTHER,
}


class ContactVersionConflict(AccessValidationError):
    def __init__(self, current):
        super().__init__("contact_version_conflict", "This person was changed by someone else. Reload and try again.")
        self.current = current


@dataclass(frozen=True)
class LinkResult:
    lead: object
    link: object
    changed: bool


@dataclass(frozen=True)
class PersonResult:
    contact: object
    changed: bool


def links_of(lead):
    """The deal's links, primary first, then in order, with each person and their numbers."""
    return (
        LeadContact.objects.filter(company_id=lead.company_id, lead=lead)
        .select_related("contact")
        .prefetch_related("contact__points")
        .order_by("-is_primary", "position", "created_at", "id")
    )


def visible_lead_contacts(company_id, membership_id, lead_scope, lead_id):
    """(lead, links) for a lead the member may see."""
    lead = scope.get_visible_lead(company_id, membership_id, lead_scope, lead_id)
    return lead, links_of(lead)


# --- validation -----------------------------------------------------------------------------


def _check_role(role):
    if role not in c.CONTACT_ROLE_VALUES:
        raise AccessValidationError("invalid_role", "Unknown contact role.")


def _check_side(role, side):
    if side not in ("", *c.CONTACT_SIDE_VALUES):
        raise AccessValidationError("invalid_side", "Side must be buyer, seller or both.")
    if side and role not in c.ROLES_WITH_SIDE:
        raise AccessValidationError("side_not_allowed", "Only a Realtor, Title co. or Attorney can have a side on this deal.")


def _check_label(label):
    if label != label.strip() or len(label) > c.LABEL_MAX:
        raise AccessValidationError("invalid_label", f"A label is trimmed and at most {c.LABEL_MAX} characters.")


def _named(first_name, last_name, company_name, kind):
    """The naming rule of ``Contact`` (``contacts.models.HAS_A_NAME``), checked before writing."""
    return bool(first_name or last_name or (company_name and kind in COMPANY_ONLY_KINDS))


def _locked_link(lead, link_id):
    link = (
        LeadContact.objects.select_for_update(no_key=True, of=("self",))
        .filter(company_id=lead.company_id, lead=lead, pk=link_id)
        .first()
    )
    if link is None:
        raise AccessValidationError("contact_link_not_found", "This person is not on this lead.")
    return link


# --- deal level -----------------------------------------------------------------------------


@retry_on_deadlock
def add_contact(actor, company_id, effective, lead_id, expected_version, *, role, side="", label="",
                contact_id=None, person=None):
    """
    Put a person on the deal: an existing person of the company (``contact_id``) or a new one
    (``person``: first_name / last_name (at least one), optional company_name, notes, kind).
    """
    if (contact_id is None) == (person is None):
        raise AccessValidationError("invalid_request", "Send either contact or person.")
    _check_role(role)
    _check_side(role, side)
    _check_label(label)
    if person is not None:
        first, last = person.get("first_name", ""), person.get("last_name", "")
        if not (first or last):
            raise AccessValidationError("name_required", "A first or last name is required.")
        kind = person.get("kind") or KIND_FOR_ROLE[role]
        if kind not in ContactKind.values:
            raise AccessValidationError("invalid_kind", "Unknown person kind.")
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        if person is None:
            contact = Contact.objects.filter(company_id=company_id, pk=contact_id, deleted_at__isnull=True).first()
            if contact is None:
                raise AccessValidationError("contact_not_found", "No such person.")
            if LeadContact.objects.filter(company_id=company_id, lead=lead, contact=contact).exists():
                raise AccessValidationError("contact_already_on_lead", "This person is already on this lead.")
        else:
            contact = Contact.objects.create(
                company_id=company_id, kind=kind, first_name=first, last_name=last,
                company_name=person.get("company_name", ""), notes=person.get("notes", ""),
            )
        links = LeadContact.objects.filter(company_id=company_id, lead=lead)
        primary = role == c.SELLER and not links.filter(is_primary=True).exists()
        top = links.aggregate(top=Max("position"))["top"]
        link = LeadContact.objects.create(
            company_id=company_id, lead=lead, contact=contact, role=role, side=side, label=label,
            is_primary=primary, position=0 if top is None else top + 1,
        )
        _save(lead, [])
        _event(lead, actor, c.CONTACT_ADDED, link=str(link.pk), contact=str(contact.pk), role=role, side=side,
               is_primary=primary, new_person=person is not None)
        return LinkResult(lead, link, True)


@retry_on_deadlock
def update_link(actor, company_id, effective, lead_id, link_id, expected_version, changes):
    """Change this deal's role / side / label of the person, or make them the primary contact."""
    unknown = set(changes) - set(LINK_FIELDS)
    if unknown:
        raise AccessValidationError("unknown_field", f"Not editable: {', '.join(sorted(unknown))}.")
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        link = _locked_link(lead, link_id)
        role = changes.get("role", link.role)
        side = changes.get("side", link.side)
        label = changes.get("label", link.label)
        _check_role(role)
        _check_side(role, side)
        _check_label(label)
        if changes.get("is_primary") is False and link.is_primary:
            raise AccessValidationError(
                "cannot_unset_primary", "A deal keeps one primary contact: make another person primary instead.",
            )
        diff = {name: {"old": getattr(link, name), "new": value}
                for name, value in (("role", role), ("side", side)) if getattr(link, name) != value}
        label_changed = label != link.label
        promote = changes.get("is_primary") is True and not link.is_primary
        if not diff and not label_changed and not promote:
            return LinkResult(lead, link, False)

        previous = None
        if promote:
            previous = (
                LeadContact.objects.select_for_update(no_key=True, of=("self",))
                .filter(company_id=company_id, lead=lead, is_primary=True).first()
            )
            if previous is not None:
                # Cleared first: the one-primary index is not deferrable. Plain UPDATEs: neither the
                # lead nor the person of an existing link changes, so the save() company check (two
                # reads) is not needed; the composite foreign keys still hold in PostgreSQL.
                LeadContact.objects.filter(pk=previous.pk).update(is_primary=False)
        link.role, link.side, link.label = role, side, label
        if promote:
            link.is_primary = True
        LeadContact.objects.filter(pk=link.pk).update(role=role, side=side, label=label, is_primary=link.is_primary)
        _save(lead, [])
        if diff or label_changed:
            _event(lead, actor, c.CONTACT_LINK_UPDATED, link=str(link.pk), contact=str(link.contact_id),
                   changes=diff, label_changed=label_changed)
        if promote:
            _event(lead, actor, c.PRIMARY_CONTACT_CHANGED, link=str(link.pk), contact=str(link.contact_id),
                   previous_link=str(previous.pk) if previous else None,
                   previous_contact=str(previous.contact_id) if previous else None)
        return LinkResult(lead, link, True)


@retry_on_deadlock
def remove_link(actor, company_id, effective, lead_id, link_id, expected_version):
    """Take a person off the deal (the link only). The primary contact must be replaced first."""
    with transaction.atomic():
        lead = _locked(actor, company_id, effective, lead_id, expected_version, EDIT)
        link = _locked_link(lead, link_id)
        if link.is_primary:
            raise AccessValidationError(
                "primary_contact_locked", "The primary contact cannot be removed. Make another person primary first.",
            )
        link_pk, contact_pk, role = str(link.pk), str(link.contact_id), link.role
        link.delete()
        _save(lead, [])
        _event(lead, actor, c.CONTACT_REMOVED, link=link_pk, contact=contact_pk, role=role)
        return lead


# --- person level ---------------------------------------------------------------------------


@retry_on_deadlock
def update_person(actor, company_id, effective, lead_id, link_id, expected_contact_version, changes):
    """
    Edit the shared person through a deal the member may see. Unchanged values change nothing (no
    version increment, no event).
    """
    unknown = set(changes) - set(PERSON_FIELDS)
    if unknown:
        raise AccessValidationError("unknown_field", f"Not editable: {', '.join(sorted(unknown))}.")
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this person.")
    if "kind" in changes and changes["kind"] not in ContactKind.values:
        raise AccessValidationError("invalid_kind", "Unknown person kind.")
    with transaction.atomic():
        lead = scope.get_visible_lead(company_id, actor.membership_id, scope.scope_of(effective), lead_id)
        _share_lock(LeadContact, link_id)
        link = LeadContact.objects.filter(company_id=company_id, lead=lead, pk=link_id).first()
        if link is None:
            raise AccessValidationError("contact_link_not_found", "This person is not on this lead.")
        contact = (
            Contact.objects.select_for_update(no_key=True)
            .filter(company_id=company_id, pk=link.contact_id, deleted_at__isnull=True).first()
        )
        if contact is None:
            raise AccessValidationError("contact_not_found", "No such person.")
        if contact.version != expected_contact_version:
            raise ContactVersionConflict(contact.version)
        wanted = {name: changes.get(name, getattr(contact, name)) for name in PERSON_FIELDS}
        if not _named(wanted["first_name"], wanted["last_name"], wanted["company_name"], wanted["kind"]):
            raise AccessValidationError(
                "name_required", "A first or last name is required (an organisation name alone only for Title co. or Attorney).",
            )
        fields = [name for name in PERSON_FIELDS if getattr(contact, name) != wanted[name]]
        if not fields:
            return PersonResult(contact, False)
        for name in fields:
            setattr(contact, name, wanted[name])
        contact.version += 1
        contact.save(update_fields=[*fields, "version", "updated_at"])
        _event(lead, actor, c.CONTACT_UPDATED, link=str(link.pk), contact=str(contact.pk), fields=fields)
        return PersonResult(contact, True)
