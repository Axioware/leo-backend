"""
Stage L1a: fixed vocabularies of the lead record.

SEATS. LEO's lead record shows "team seats" (spec: five; the modules map lists Sales, Operations,
TC, Underwriter, Manager and VA; the clone UI has the five without VA). Five are supported now.
Adding VA later means one entry here plus a migration that widens the database check (the check
is generated from this tuple): no model, table or API change.

TEMPERATURE. LEO shows a temperature on every lead (spec-confirmed); the values hot / warm / cold,
or none, come from the clone UI and are not verified against live LEO.
"""

SALES, OPERATIONS, TC, UNDERWRITER, MANAGER = "sales", "operations", "tc", "underwriter", "manager"

SEAT_ROLES = (
    (SALES, "Sales"),
    (OPERATIONS, "Operations"),
    (TC, "TC"),
    (UNDERWRITER, "Underwriter"),
    (MANAGER, "Manager"),
)
SEAT_ROLE_VALUES = tuple(value for value, _ in SEAT_ROLES)

HOT, WARM, COLD = "hot", "warm", "cold"
TEMPERATURES = ((HOT, "Hot"), (WARM, "Warm"), (COLD, "Cold"))

# LeadContact.role (L1b-4a.1). The role options LEO shows when a person is put on a deal (LEO observed;
# fixed, not company-configurable): two from Seller Contacts, eight from the Operation ("Dispo")
# Database. L1a's co_owner / representative (from the schema document, never LEO) were retired by
# leads.0003: co_owner -> family, representative -> other.
SELLER, FAMILY = "seller", "family"
REALTOR, TITLE, BUYER, ATTORNEY = "realtor", "title", "buyer", "attorney"
PHOTOGRAPHER, REPAIRS, JV, OTHER = "photographer", "repairs", "jv", "other"
SELLER_CONTACT_ROLES = ((SELLER, "Seller"), (FAMILY, "Family or friend"))
DISPO_DATABASE_ROLES = (
    (REALTOR, "Realtor"), (TITLE, "Title co."), (BUYER, "Buyer"), (ATTORNEY, "Attorney"),
    (PHOTOGRAPHER, "Photographer"), (REPAIRS, "Repairs"), (JV, "JV partner"), (OTHER, "Other"),
)
CONTACT_ROLES = SELLER_CONTACT_ROLES + DISPO_DATABASE_ROLES
CONTACT_ROLE_VALUES = tuple(value for value, _ in CONTACT_ROLES)
LEGACY_CONTACT_ROLES = {"co_owner": FAMILY, "representative": OTHER}  # leads.0003 conversion

# LeadContact.side, "Side on this deal" (LEO observed on Realtor and Title co.; the manual also names
# Attorney). Optional: "" = not set. Only these roles may carry a side.
BUYER_SIDE, SELLER_SIDE, BOTH_SIDES = "buyer", "seller", "both"
CONTACT_SIDES = ((BUYER_SIDE, "Buyer side"), (SELLER_SIDE, "Seller side"), (BOTH_SIDES, "Both sides"))
CONTACT_SIDE_VALUES = tuple(value for value, _ in CONTACT_SIDES)
ROLES_WITH_SIDE = (REALTOR, TITLE, ATTORNEY)
LABEL_MAX = 60

# LeadEvent.kind values written in L1a. Later phases add their own; the column is not limited by
# a database check so that adding a kind needs no migration.
LEAD_CREATED = "lead_created"
PROPERTY_ADDED = "property_added"
SEAT_ASSIGNED = "seat_assigned"
# L1b-1
LEAD_UPDATED = "lead_updated"
STAGE_CHANGED = "stage_changed"
LEAD_ARCHIVED = "lead_archived"
LEAD_UNARCHIVED = "lead_unarchived"
LEAD_DELETED = "lead_deleted"
# L1b-2
SEAT_CLEARED = "seat_cleared"
# L1b-3 (identifiers only in their data: never a note's text)
NOTE_ADDED = "note_added"
NOTE_EDITED = "note_edited"
NOTE_PINNED = "note_pinned"
NOTE_UNPINNED = "note_unpinned"
NOTE_DELETED = "note_deleted"
TAG_ADDED = "tag_added"
TAG_REMOVED = "tag_removed"
# L1b-4a.1 (identifiers and vocabulary values only: never a name, label text or note text)
CONTACT_ADDED = "contact_added"
CONTACT_LINK_UPDATED = "contact_link_updated"
PRIMARY_CONTACT_CHANGED = "primary_contact_changed"
CONTACT_REMOVED = "contact_removed"
CONTACT_UPDATED = "contact_updated"
CONTACT_ROLE_MIGRATED = "contact_role_migrated"  # written by leads.0003 for each converted legacy role
# D2.3b-1 (the deal id and the changed fields' old / new values)
DEAL_UPDATED = "deal_updated"  # D2.3b-1: a Deal field changed (data: deal, changes)

# LeadGateRecord.gate (D2.2c-2 Phase 2): the gates a submitted move form can record. The values equal
# ``gates.<GATE>.key``. under_contract is reserved for the hand-off milestone (nothing writes it yet).
GATE_COLD, GATE_DEAD, GATE_CANCELLED, GATE_UNDER_CONTRACT = "cold", "dead", "cancelled", "under_contract"
RECORD_GATES = (
    (GATE_COLD, "Cold"), (GATE_DEAD, "Dead"), (GATE_CANCELLED, "Cancelled"), (GATE_UNDER_CONTRACT, "Under Contract"),
)
RECORD_GATE_VALUES = tuple(value for value, _ in RECORD_GATES)

MONEY_FIELDS = ("asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao", "list_price")
