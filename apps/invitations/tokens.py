"""
Invitation tokens. The implementation moved to ``apps.common.tokens`` (shared with
email verification and password reset); this module keeps the old import path and
the exact same behaviour.
"""

from apps.common.tokens import MAX_TOKEN_LENGTH, TOKEN_BYTES, digest, new_token, well_formed

__all__ = ["MAX_TOKEN_LENGTH", "TOKEN_BYTES", "digest", "new_token", "well_formed"]
