import re
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError

# lowercase letters, digits and single hyphens; must start and end with an
# alphanumeric character
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def validate_lowercase_slug(value):
    if not _SLUG_RE.fullmatch(value):
        raise ValidationError(
            "Use lowercase letters, numbers and single hyphens only; the slug "
            "must start and end with a letter or number.",
            code="invalid_slug",
        )


def validate_company_slug(value):
    # Kept under this name because the applied migration 0002 references it.
    validate_lowercase_slug(value)


def validate_iana_timezone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValidationError(
            "Enter a valid IANA time zone name, for example 'America/Los_Angeles'.",
            code="invalid_timezone",
        )


# Lenient phone rule (Stage 10, step 5). LEO's rules are not documented: this is our choice.
# Only ASCII digits, spaces and + ( ) - . characters, with 7 to 15 digits. The value is kept
# exactly as entered (no E.164 rewriting, no country assumed). Empty means "no phone".
_PHONE_RE = re.compile(r"[0-9 +().\-]+")
PHONE_MIN_DIGITS = 7
PHONE_MAX_DIGITS = 15


def validate_phone(value):
    if value == "":
        return
    digits = sum(ch in "0123456789" for ch in value) if isinstance(value, str) else 0
    if (
        not isinstance(value, str)
        or not _PHONE_RE.fullmatch(value)
        or not PHONE_MIN_DIGITS <= digits <= PHONE_MAX_DIGITS
    ):
        raise ValidationError(
            f"Enter a phone number with {PHONE_MIN_DIGITS} to {PHONE_MAX_DIGITS} digits, using only "
            "digits, spaces and + ( ) - . characters.",
            code="invalid_phone",
        )


# Characters refused in names people see (Stage 10: profile names in step 5, workspace names in
# step 6): controls (tab, newline, NUL...), lone surrogates (PostgreSQL cannot store them), line
# and paragraph separators, and the bidirectional embedding/override/isolate controls that can
# make a name display as something else.
BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
REFUSED_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})


def has_forbidden_characters(value):
    """True if ``value`` contains a character refused in a displayed name."""
    return any(ch in BIDI_CONTROLS or unicodedata.category(ch) in REFUSED_CATEGORIES for ch in value)
