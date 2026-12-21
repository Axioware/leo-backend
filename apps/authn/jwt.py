"""
JWT construction and decoding for sessions. SimpleJWT's token classes and blacklist TABLES are
used; its issuing path is not, for two reasons:

* ``RefreshToken.for_user()`` stores the FULL refresh token in ``OutstandingToken.token``. A
  database leak would hand out usable refresh tokens. We store the SHA-256 digest of the token
  there instead (nothing reads that column; the jti identifies a token).
* Rotation must be atomic (see ``apps.authn.sessions``), which the stock serializer is not.

Claims: ``user_id`` (a UUID), ``cv`` (credentials version at issue), ``sst`` (session start, epoch
seconds, carried unchanged across rotations). Nothing else: no workspace, permission or email.
"""

import hashlib

from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import datetime_from_epoch

CV_CLAIM = "cv"
SST_CLAIM = "sst"
MAX_RAW_LENGTH = 4096


def new_pair(user, session_start):
    """Create a refresh token (recorded as outstanding, digest only) and its access token."""
    refresh = RefreshToken()  # a new token: exp, iat and jti already set
    refresh[api_settings.USER_ID_CLAIM] = str(getattr(user, api_settings.USER_ID_FIELD))
    refresh[CV_CLAIM] = user.credentials_version
    refresh[SST_CLAIM] = int(session_start)
    raw = str(refresh)
    OutstandingToken.objects.create(
        user=user, jti=refresh[api_settings.JTI_CLAIM], token=hashlib.sha256(raw.encode()).hexdigest(),
        created_at=timezone.now(), expires_at=datetime_from_epoch(refresh["exp"]),
    )
    return {"access": str(refresh.access_token), "refresh": raw}


def decode_refresh(raw):
    """The payload of a well-formed, correctly signed, unexpired refresh token, or None."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_RAW_LENGTH or not raw.isascii():
        return None
    try:
        payload = token_backend.decode(raw, verify=True)
    except Exception:  # TokenBackendError and anything a malformed token provokes
        return None
    if payload.get(api_settings.TOKEN_TYPE_CLAIM) != "refresh":
        return None
    needed = (api_settings.USER_ID_CLAIM, api_settings.JTI_CLAIM, CV_CLAIM, SST_CLAIM)
    if any(claim not in payload for claim in needed):
        return None
    if not isinstance(payload[CV_CLAIM], int) or not isinstance(payload[SST_CLAIM], int):
        return None
    return payload
