"""
Stage L1b-3: the company's lead tags (``Tag``) and the tags on a lead (``LeadTag``).

LEO (spec, Settings -> Pipelines, observed live): "Lead Tags ('Your own labels for deals') ... 'Your
tags' list with a color per tag, click to rename, usage count ('on N deals'), and 'Add tag'. Tags set
nothing off; they only label and filter." The modules map: "Admin defines, users or imports fill";
the lead record has a tag picker.

Two separate powers (approved):
  - the CATALOGUE (create, rename, recolour) needs ``settings.pipelines``: an Admin permission that
    can be granted to a User individually (registry: default Admin only, not Read-Only-safe). Being
    able to tag leads never gives it;
  - TAGGING a lead (add / remove) needs ``leads.edit`` and a visible lead.

Not implemented (deferred): deleting or archiving a tag (LEO showed only add and rename), the
"Use custom tags on leads" switch, tag webhooks, bulk tagging.

Catalogue rules: the name is trimmed, 1 to 60 characters, unique in the company ignoring case
(the database's ``Lower(name)`` unique index decides; a clash is 409 ``tag_name_taken``); the colour
is empty or ``#rrggbb`` (the clone's colour picker), stored lower-case. Catalogue changes write no
audit log (approved). Tags are company-wide.

Duplicate names (L1b-3.1): the pre-check compares ``Lower(name)`` with ``Lower(<input>)`` — the
unique index's own expression — so it agrees with the database for every character (``iexact``
compares UPPER(), which differs for e.g. "ẞ" / "ß" or the Kelvin sign). As a second guard, an
``IntegrityError`` raised by exactly ``leads_tag_company_name_unique`` (also a concurrent insert) is
reported as 409 ``tag_name_taken``; any other integrity error propagates unchanged.

Tagging rules: a tag already on the lead (add) or not on it (remove) is a no-op: no event, no
version change. A real change increments the lead ``version`` (without requiring
``expected_version``: adding / removing one tag cannot overwrite anyone's other change) and writes
``tag_added`` / ``tag_removed`` {tag} in the same transaction, under the lead's row lock (no joins),
which also serialises concurrent tagging of one lead. Archived leads accept tags.
"""

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Value
from django.db.models.functions import Lower

from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.common.retry import retry_on_deadlock

from . import constants as c
from . import scope
from .editing import EDIT, Result, _event, _lock_visible, _save
from .models import LeadTag, Tag

MANAGE = "settings.pipelines"
NAME_UNIQUE = "leads_tag_company_name_unique"


class TagNameTaken(AccessValidationError):
    def __init__(self):
        super().__init__("tag_name_taken", "A tag with this name already exists.")


# --- catalogue ------------------------------------------------------------------------------


def company_tags(company_id, membership_id, lead_scope):
    """
    The company's tags, by name, each with ``usage_count``: the non-deleted leads carrying it that
    THIS member may see (so the count reveals nothing outside the member's lead scope). One query.
    """
    visible = scope.visible_leads(company_id, membership_id, lead_scope).values("pk")
    return (
        Tag.objects.filter(company_id=company_id)
        .annotate(usage_count=Count("lead_links", filter=Q(lead_links__lead_id__in=visible)))
        .order_by(Lower("name"), "id")
    )


def _require_manage(effective):
    if not effective.allows(MANAGE):
        raise AccessDenied("not_authorized", "You cannot manage tags.")


def _name_taken(company_id, name, exclude_pk=None):
    """Whether another tag of the company has this name, compared as the unique index does: Lower()."""
    clash = Tag.objects.annotate(lowered=Lower("name")).filter(company_id=company_id, lowered=Lower(Value(name)))
    if exclude_pk is not None:
        clash = clash.exclude(pk=exclude_pk)
    return clash.exists()


def _violates_name_unique(error):
    """True only if ``error`` was raised by the tag-name unique constraint (PostgreSQL or SQLite)."""
    diag = getattr(getattr(error, "__cause__", None), "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint is not None:
        return constraint == NAME_UNIQUE
    # SQLite names a violated unique index in its message: "UNIQUE constraint failed: index '<name>'".
    return f"index '{NAME_UNIQUE}'" in str(error)


def _save_tag(tag, fields=None):
    try:
        with transaction.atomic():
            tag.save(update_fields=fields) if fields else tag.save()
    except IntegrityError as error:
        if _violates_name_unique(error):
            raise TagNameTaken() from None
        raise


@retry_on_deadlock
def create_tag(actor, company_id, effective, name, color=""):
    _require_manage(effective)
    with transaction.atomic():
        if _name_taken(company_id, name):
            raise TagNameTaken()
        tag = Tag(company_id=company_id, name=name, color=color)
        _save_tag(tag)
        return tag


@retry_on_deadlock
def update_tag(actor, company_id, effective, tag_id, changes):
    """``changes``: any of ``name`` and ``color``. Unchanged values write nothing."""
    _require_manage(effective)
    with transaction.atomic():
        tag = Tag.objects.select_for_update(no_key=True).filter(company_id=company_id, pk=tag_id).first()
        if tag is None:
            raise AccessValidationError("tag_not_found", "No such tag.")
        fields = [name for name in ("name", "color") if name in changes and changes[name] != getattr(tag, name)]
        if not fields:
            return tag
        if "name" in fields and _name_taken(company_id, changes["name"], exclude_pk=tag.pk):
            raise TagNameTaken()
        for name in fields:
            setattr(tag, name, changes[name])
        _save_tag(tag, [*fields, "updated_at"])
        return tag


# --- tags on a lead -------------------------------------------------------------------------


def _locked_lead_and_tag(actor, company_id, effective, lead_id, tag_id):
    if not effective.allows(EDIT):
        raise AccessDenied("not_authorized", "You cannot change this lead.")
    lead = _lock_visible(actor, company_id, effective, lead_id)
    tag = Tag.objects.filter(company_id=company_id, pk=tag_id).first()
    if tag is None:
        raise AccessValidationError("tag_not_found", "No such tag.")
    return lead, tag


@retry_on_deadlock
def add_tag(actor, company_id, effective, lead_id, tag_id):
    with transaction.atomic():
        lead, tag = _locked_lead_and_tag(actor, company_id, effective, lead_id, tag_id)
        # LeadTag rows are only written under their lead's lock, so this read is stable.
        if LeadTag.objects.filter(lead=lead, tag=tag).exists():
            return Result(lead, False)
        LeadTag.objects.create(company_id=company_id, lead=lead, tag=tag)
        _save(lead, [])
        _event(lead, actor, c.TAG_ADDED, tag=str(tag.pk))
        return Result(lead, True)


@retry_on_deadlock
def remove_tag(actor, company_id, effective, lead_id, tag_id):
    with transaction.atomic():
        lead, tag = _locked_lead_and_tag(actor, company_id, effective, lead_id, tag_id)
        deleted, _ = LeadTag.objects.filter(lead=lead, tag=tag).delete()
        if not deleted:
            return Result(lead, False)
        _save(lead, [])
        _event(lead, actor, c.TAG_REMOVED, tag=str(tag.pk))
        return Result(lead, True)
