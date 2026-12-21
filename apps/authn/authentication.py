"""
Access-token authentication: SimpleJWT's, plus the credentials-version check.

SimpleJWT already loads the user on every request and refuses an inactive one. This adds
one rule: the token's ``cv`` claim must equal the account's current ``credentials_version``.
A password change, reset or "sign out everywhere" bumps the version, so every access token
issued before it stops working on the next request. Tokens carry no workspace, permission or
email claims: what a person may do is decided per request from their current memberships.
"""

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed, InvalidToken

from .jwt import CV_CLAIM


class SessionJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        # Unknown or inactive users are refused by SimpleJWT itself, with its own structured
        # body {"detail", "code"} (user_not_found / user_inactive). Let that pass through as is.
        user = super().get_user(validated_token)
        if validated_token.get(CV_CLAIM) != user.credentials_version:
            # SimpleJWT's exception class, so the body has the same {"detail", "code"} shape.
            raise AuthenticationFailed("This session has ended. Sign in again.", code="token_revoked")
        return user


class OptionalSessionJWTAuthentication(SessionJWTAuthentication):
    """
    For public endpoints where a signed-in user is optional (invitation acceptance).

    A valid access token identifies its user exactly as ``SessionJWTAuthentication`` does
    (signature, expiry, active account, credentials version). A missing, malformed, expired,
    revoked or otherwise invalid token does NOT fail the request and does NOT identify anyone:
    the caller is anonymous. A stale token left in a browser therefore cannot block a public
    flow, and it can never act as its former user either. Whatever an anonymous caller may do
    is decided by the endpoint (acceptance: an existing account must sign in; only the emailed
    link creates an account).
    """

    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except (AuthenticationFailed, InvalidToken):
            return None


try:  # OpenAPI: describe this class exactly as SimpleJWT's own authenticator
    from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme

    class SessionJWTScheme(SimpleJWTScheme):
        target_class = "apps.authn.authentication.SessionJWTAuthentication"
        name = "jwtAuth"
        priority = 1

    class OptionalSessionJWTScheme(SimpleJWTScheme):
        """The same ``jwtAuth`` scheme, but optional. It registers no component of its own (the
        default authenticator already defines ``jwtAuth``), it only references it."""

        target_class = "apps.authn.authentication.OptionalSessionJWTAuthentication"
        name = []  # no component of its own
        priority = 1

        def get_security_definition(self, auto_schema):
            return []

        def get_security_requirement(self, auto_schema):
            return [{"jwtAuth": []}, {}]  # signed in or anonymous
except ImportError:  # pragma: no cover
    pass
