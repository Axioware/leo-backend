import hashlib

from apps.common import tokens
from apps.invitations import tokens as invitation_tokens


def test_a_token_is_256_bits_url_safe_and_unique():
    seen = {tokens.new_token()[0] for _ in range(50)}
    assert len(seen) == 50
    for token in seen:
        assert len(token) == 43 and token.isascii() and set(token) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )


def test_the_digest_is_sha256_hex_and_matches_new_token():
    raw, digest = tokens.new_token()
    assert digest == hashlib.sha256(raw.encode()).hexdigest() == tokens.digest(raw)
    assert len(digest) == 64 and digest != raw


def test_well_formed_limits():
    assert tokens.MAX_TOKEN_LENGTH == 128
    assert tokens.well_formed("a" * 128) and not tokens.well_formed("a" * 129)
    assert not tokens.well_formed("") and not tokens.well_formed("é" * 10)
    assert not tokens.well_formed(None) and not tokens.well_formed(b"abc") and not tokens.well_formed(12)


def test_invitations_keep_their_import_path_and_behaviour():
    """Stage 9 imports ``apps.invitations.tokens``: it must be the very same functions."""
    for name in ("new_token", "digest", "well_formed", "MAX_TOKEN_LENGTH", "TOKEN_BYTES"):
        assert getattr(invitation_tokens, name) is getattr(tokens, name)
