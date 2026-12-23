"""
Stage L1a: US-aware phone normalisation for duplicate detection.

The number a person typed is ALWAYS stored unchanged (``ContactPoint.value``). This module only
derives ``normalized_value``, the canonical form used to find the same number twice, and returns
None whenever it is not confident, so nothing is ever silently rewritten:

  "(312) 555-0142", "312.555.0142", "3125550142"   -> "+13125550142"
  "1 312 555 0142", "+1 312-555-0142"               -> "+13125550142"
  "+44 20 7946 0958"                                -> "+442079460958"  (international, kept as given)
  "312-555-0142 ext 12", "312 555 0142 x12"         -> None  (extension: not matched)
  "555-0142", "011 44 20 7946 0958", "call me"      -> None  (incomplete, no "+", or not a number)
  "(112) 555-0142"                                  -> None  (not a valid North American number)

North American numbers (NANP) need an area code and exchange that start with 2-9. International
numbers must be written with a leading "+" and have 8 to 15 digits (E.164); their digits are kept
as they are, never reinterpreted. This is an implementation decision: LEO's own rules for
matching numbers are not verified.
"""

import re

_EXTENSION = re.compile(r"(?:ext\.?|extension|x|#)\s*\d+\s*$", re.IGNORECASE)
_ALLOWED = re.compile(r"^\+?[\d\s().\-]+$")


def normalize_phone(raw):
    """The canonical E.164 form of ``raw``, or None when it cannot be determined with confidence."""
    text = (raw or "").strip()
    if not text or _EXTENSION.search(text) or not _ALLOWED.match(text):
        return None
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        if len(digits) == 11 and digits[0] == "1":
            return f"+{digits}" if _nanp(digits[1:]) else None
        return f"+{digits}" if 8 <= len(digits) <= 15 and digits[0] != "0" else None
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) == 10 and _nanp(digits):
        return f"+1{digits}"
    return None


def _nanp(ten):
    return ten[0] in "23456789" and ten[3] in "23456789"


def normalize_email(raw):
    """Lower-cased, trimmed email used for matching (the stored value keeps its case)."""
    return (raw or "").strip().lower() or None
