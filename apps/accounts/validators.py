import re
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
