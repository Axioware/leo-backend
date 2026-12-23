"""Stage L1a: phone normalisation never guesses."""

import pytest

from apps.contacts.phones import normalize_email, normalize_phone


@pytest.mark.parametrize("raw", [
    "(312) 555-0142", "312.555.0142", "3125550142", "312-555-0142", "1 312 555 0142",
    "+1 312-555-0142", "+13125550142", "  312 555 0142  ", "1-312-555-0142",
])
def test_us_numbers_normalise_to_e164(raw):
    assert normalize_phone(raw) == "+13125550142"


@pytest.mark.parametrize("raw, expected", [
    ("+44 20 7946 0958", "+442079460958"),
    ("+49 30 123456", "+4930123456"),
    ("+52 55 1234 5678", "+525512345678"),
])
def test_international_numbers_keep_their_digits(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", [
    None, "", "   ",
    "312-555-0142 ext 12", "312 555 0142 x12", "312-555-0142 ext. 7", "3125550142#4", "312 555 0142 extension 3",
    "555-0142",                 # incomplete
    "011 44 20 7946 0958",      # international without "+"
    "call me", "312-555-0142!", "312/555/0142",
    "(112) 555-0142",           # area code starts with 1
    "(312) 155-0142",           # exchange starts with 1
    "+1 112 555 0142",
    "+0 123 456 789",           # E.164 never starts with 0
    "+1234567",                 # too short
    "+1234567890123456",        # too long
    "21 312 555 0142",          # 12 digits without "+"
])
def test_uncertain_numbers_are_not_normalised(raw):
    assert normalize_phone(raw) is None


def test_email_is_lowercased_and_trimmed():
    assert normalize_email("  Pat@Example.COM ") == "pat@example.com"
    assert normalize_email("") is None
