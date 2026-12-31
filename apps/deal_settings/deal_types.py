"""
Stage D2.2c-2 Phase 1: the stable keys of the default deal types.

Behaviour is keyed on these keys, never on a label (owner decision Q1/Q6): a company may rename
"Retail Listing", and it keeps its listing fields because its key stays ``retail_listing``.

[DOC] built-in deal types: Novation, Cash, Creative, Wholetail, Fix and Flip, Buy and Hold, JV
("can only be disabled"). [OWNER] Retail Listing is a deal type with conditional fields; whether
LEO ships it as built-in is [UNK] (design R5), so it is seeded as built-in here [PROP].
[LEO] Cash MLS and Pending / On Hold / Future are in LEO's Under Contract deal-type list; [OWNER]
D2.2c-3 H1: they are built-in defaults, after Retail Listing (disable only, like the others).
"""

NOVATION = "novation"
CASH = "cash"
CREATIVE = "creative"
WHOLETAIL = "wholetail"
FIX_AND_FLIP = "fix_and_flip"
BUY_AND_HOLD = "buy_and_hold"
JV = "jv"
RETAIL_LISTING = "retail_listing"
CASH_MLS = "cash_mls"
PENDING_ON_HOLD_FUTURE = "pending_on_hold_future"

# A deal of this type uses ``listed_at`` and ``listing_agreement_sent_on`` and never the contract
# fields; every other type the reverse (``apps.deals.models.Deal``).
LISTING_KEYS = frozenset({RETAIL_LISTING})
