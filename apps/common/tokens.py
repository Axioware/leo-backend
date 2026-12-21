"""
Shared secret-token helpers (invitations, email verification, password reset).

A token is 256 bits from ``secrets`` (URL-safe). Only its SHA-256 digest is
stored: with that much entropy a fast hash cannot be brute-forced, and a leaked
database row cannot be turned back into a working link. The raw token exists
only in the emailed link and in memory while the link is built and emailed.
"""

import hashlib
import secrets

TOKEN_BYTES = 32
MAX_TOKEN_LENGTH = 128  # a real token is 43 characters; refuse anything absurd before hashing


def new_token():
    """Return ``(raw_token, digest)``."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    return token, digest(token)


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def well_formed(token):
    return isinstance(token, str) and 0 < len(token) <= MAX_TOKEN_LENGTH and token.isascii()
