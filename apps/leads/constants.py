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

# LeadContact.role. Taken from the schema document's example (seller, co-owner, authorized
# representative); LEO's own role labels are NOT verified.
SELLER, CO_OWNER, REPRESENTATIVE, OTHER = "seller", "co_owner", "representative", "other"
CONTACT_ROLES = ((SELLER, "Seller"), (CO_OWNER, "Co-owner"), (REPRESENTATIVE, "Representative"), (OTHER, "Other"))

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

MONEY_FIELDS = ("asking_price", "last_offer", "arv", "cash_mao", "rehab_estimate", "novation_mao", "list_price")
