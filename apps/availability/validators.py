from apps.accounts.validators import validate_iana_timezone


def validate_optional_iana_timezone(value):
    """Empty means "use the company's time zone"; anything else must be an IANA name."""
    if value != "":
        validate_iana_timezone(value)
