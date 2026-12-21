"""
Authentication endpoints (Stage 10): email verification, self-registration, sessions
(login, refresh, logout) and passwords (forgot, reset, change), plus the signed-in person's
own profile and workspace list (step 5). Everything is public except password change and the
``me`` endpoints, which need a signed-in account. Every public endpoint is throttled and
answers with the same body for every account state where that matters (no enumeration);
nothing here is ever cached.
"""

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.generics import ListAPIView
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.provisioning import ProvisioningError, create_additional_workspace
from apps.accounts.serializers import WorkspaceSerializer
from apps.accounts.services import ProfileError, active_workspaces, update_profile
from apps.common.drf import NoStoreMixin

from . import services, sessions
from .exceptions import AuthError
from .serializers import (
    PasswordChangeSerializer,
    PasswordForgotSerializer,
    PasswordResetDoneSerializer,
    PasswordResetSerializer,
    LoginSerializer,
    MeSerializer,
    ProfileUpdateSerializer,
    RefreshSerializer,
    TokenPairSerializer,
    DetailSerializer,
    RegisterCompleteSerializer,
    RegisteredSerializer,
    RegisterRequestSerializer,
    ResendVerificationSerializer,
    VerifiedSerializer,
    VerifyEmailSerializer,
    WorkspaceCreateSerializer,
)

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
GONE = {"token_used", "token_expired"}
BAD_REQUEST = {
    "invalid_token", "invalid_password", "invalid_name", "invalid_first_name", "invalid_last_name",
    "invalid_timezone", "slug_unavailable",
}


class PublicView(APIView):
    """No session, no JWT parsing (a stale Authorization header must not break a public call)."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]

    def handle_exception(self, exc):
        if isinstance(exc, (AuthError, ProvisioningError)):
            code = exc.code
            if code == "registration_disabled":
                http = status.HTTP_404_NOT_FOUND
            elif code in GONE:
                http = status.HTTP_410_GONE
            elif code == "account_inactive":
                http = status.HTTP_403_FORBIDDEN
            elif code == "account_exists":
                http = status.HTTP_409_CONFLICT
            else:
                http = status.HTTP_400_BAD_REQUEST
            return Response({"detail": exc.message, "code": code}, status=http, headers=NO_STORE)
        return super().handle_exception(exc)


class VerifyEmailView(PublicView):
    throttle_scope = "auth_public"

    @extend_schema(request=VerifyEmailSerializer, responses=VerifiedSerializer)
    def post(self, request):
        serializer = VerifyEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.verify_email(serializer.validated_data["token"])
        return Response({"email_verified": True}, headers=NO_STORE)


class ResendVerificationView(PublicView):
    throttle_scope = "auth_email"

    @extend_schema(request=ResendVerificationSerializer, responses={202: DetailSerializer})
    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.request_verification(serializer.validated_data["email"])
        return Response({"detail": services.GENERIC_RESPONSE}, status=status.HTTP_202_ACCEPTED, headers=NO_STORE)


class RegisterView(PublicView):
    """Step 1: ask for a registration link. Same answer for every address; creates nothing."""

    throttle_scope = "auth_register"

    @extend_schema(request=RegisterRequestSerializer, responses={202: DetailSerializer})
    def post(self, request):
        if not settings.SELF_REGISTRATION_ENABLED:
            raise NotFound()  # as if the route did not exist: no hint, no side effect
        serializer = RegisterRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.request_registration(serializer.validated_data["email"])
        return Response({"detail": services.GENERIC_RESPONSE}, status=status.HTTP_202_ACCEPTED, headers=NO_STORE)


class RegisterCompleteView(PublicView):
    """Step 2: the holder of the emailed link chooses the password and the workspace."""

    throttle_scope = "auth_public"

    @extend_schema(request=RegisterCompleteSerializer, responses={201: RegisteredSerializer})
    def post(self, request):
        if not settings.SELF_REGISTRATION_ENABLED:
            raise NotFound()
        serializer = RegisterCompleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        registered = services.complete_registration(
            data["token"], data["password"], workspace_name=data["workspace_name"],
            first_name=data["first_name"], last_name=data["last_name"], timezone_name=data["timezone"],
        )
        return Response(
            {"email_verified": True, "company_id": registered.company.pk, "membership_id": registered.membership.pk},
            status=status.HTTP_201_CREATED, headers=NO_STORE,
        )


# --- sessions (Stage 10, step 3) --------------------------------------------------------------------


class SessionView(PublicView):
    """Token endpoints: one error shape, WWW-Authenticate on 401, Retry-After on 429, never cached."""

    def handle_exception(self, exc):
        if isinstance(exc, sessions.SessionError):
            http = {"too_many_attempts": 429}.get(exc.code, 401)
            headers = dict(NO_STORE)
            if http == 401:
                headers["WWW-Authenticate"] = 'Bearer realm="api"'
            if exc.retry_after:
                headers["Retry-After"] = str(exc.retry_after)
            return Response({"detail": exc.message, "code": exc.code}, status=http, headers=headers)
        if isinstance(exc, Throttled):
            headers = dict(NO_STORE)
            if exc.wait:
                headers["Retry-After"] = str(int(exc.wait) + 1)
            return Response(
                {"detail": "Too many requests. Try again later.", "code": "throttled"},
                status=status.HTTP_429_TOO_MANY_REQUESTS, headers=headers,
            )
        return super().handle_exception(exc)


class LoginView(SessionView):
    throttle_scope = "auth_login"

    @extend_schema(request=LoginSerializer, responses=TokenPairSerializer)
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        pair = sessions.login(data["email"], data["password"], client_key=self.get_throttles()[0].get_ident(request))
        return Response(pair, headers=NO_STORE)


class RefreshView(SessionView):
    throttle_scope = "auth_refresh"

    @extend_schema(request=RefreshSerializer, responses=TokenPairSerializer)
    def post(self, request):
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(sessions.refresh(serializer.validated_data["refresh"]), headers=NO_STORE)


class LogoutView(SessionView):
    throttle_scope = "auth_refresh"

    @extend_schema(request=RefreshSerializer, responses={204: None})
    def post(self, request):
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        sessions.logout(serializer.validated_data["refresh"])
        return Response(status=status.HTTP_204_NO_CONTENT, headers=NO_STORE)


# --- passwords (Stage 10, step 4) ------------------------------------------------------------------


class PasswordForgotView(PublicView):
    """Always 202 with the same body: unknown, inactive and rate-limited addresses look like success."""

    throttle_scope = "auth_email"

    @extend_schema(request=PasswordForgotSerializer, responses={202: DetailSerializer})
    def post(self, request):
        serializer = PasswordForgotSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.request_password_reset(serializer.validated_data["email"])
        return Response(
            {"detail": services.PASSWORD_RESET_GENERIC}, status=status.HTTP_202_ACCEPTED, headers=NO_STORE
        )


class PasswordResetView(PublicView):
    """Spend the emailed link and set a new password. Ends every session; does not sign in."""

    throttle_scope = "auth_public"

    @extend_schema(request=PasswordResetSerializer, responses=PasswordResetDoneSerializer)
    def post(self, request):
        serializer = PasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        services.reset_password(
            data["token"], data["password"], client_key=self.get_throttles()[0].get_ident(request)
        )
        return Response({"password_reset": True}, headers=NO_STORE)


class PasswordChangeView(APIView):
    """Signed in: change the password, end every other session, get a new pair for this device."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth_password_change"

    @extend_schema(request=PasswordChangeSerializer, responses=TokenPairSerializer)
    def post(self, request):
        serializer = PasswordChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        pair = services.change_password(request.user, data["current_password"], data["new_password"])
        return Response(pair, headers=NO_STORE)

    def handle_exception(self, exc):
        if isinstance(exc, AuthError):
            http = {"too_many_attempts": 429, "account_inactive": 403}.get(exc.code, 400)
            headers = dict(NO_STORE)
            if getattr(exc, "retry_after", None):
                headers["Retry-After"] = str(exc.retry_after)
            return Response({"detail": exc.message, "code": exc.code}, status=http, headers=headers)
        if isinstance(exc, Throttled):
            headers = dict(NO_STORE)
            if exc.wait:
                headers["Retry-After"] = str(int(exc.wait) + 1)
            return Response(
                {"detail": "Too many requests. Try again later.", "code": "throttled"},
                status=status.HTTP_429_TOO_MANY_REQUESTS, headers=headers,
            )
        return super().handle_exception(exc)


# --- the signed-in person (Stage 10, step 5) ----------------------------------------------------------
#
# About the caller's OWN account, in no company: who they are, their name and phone, and the
# workspaces they can open. Everything is read from ``request.user``; there is no user id in any
# URL or parameter. A JWT is required (the default authentication also checks the credentials
# version, so a password change ends access here at once). Every response, errors included, is
# never cached. Workspace access itself is still decided per request by the company tenant check.


class SignedInView(NoStoreMixin, APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, ProfileError):
            http = status.HTTP_403_FORBIDDEN if exc.code == "account_inactive" else status.HTTP_400_BAD_REQUEST
            body = {"detail": exc.message, "code": exc.code}
            if exc.fields:
                body["fields"] = list(exc.fields)
            return Response(body, status=http)
        if isinstance(exc, Throttled):
            headers = {"Retry-After": str(int(exc.wait) + 1)} if exc.wait else {}
            return Response(
                {"detail": "Too many requests. Try again later.", "code": "throttled"},
                status=status.HTTP_429_TOO_MANY_REQUESTS, headers=headers,
            )
        return super().handle_exception(exc)


class MeView(SignedInView):
    """GET: the signed-in account. PATCH: change first name, last name and/or phone, nothing else."""

    parser_classes = [JSONParser]  # a JSON object only: no form or multipart bodies
    throttle_scope = "auth_profile"

    def get_throttles(self):
        # Profile edits are throttled per account; reading is not (like every other signed-in read).
        return [ScopedRateThrottle()] if self.request.method == "PATCH" else []

    @extend_schema(responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(request.user).data)

    @extend_schema(request=ProfileUpdateSerializer, responses=MeSerializer)
    def patch(self, request):
        return Response(MeSerializer(update_profile(request.user, request.data)).data)


WORKSPACE_FIELDS = ("name", "timezone")
WORKSPACE_FORBIDDEN = {
    "account_inactive", "email_not_verified", "workspace_limit_reached",
}


class MyWorkspacesView(NoStoreMixin, ListAPIView):
    """
    GET: the workspaces the caller can open (ACTIVE memberships), with their own access in each.
    POST (step 6): create another workspace with the caller as its Admin, when
    WORKSPACE_CREATION_ENABLED; 404 otherwise. Only ``name`` and ``timezone`` are accepted; the
    answer is the new workspace exactly as the list shows it.
    """

    serializer_class = WorkspaceSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]  # a JSON object only: no form or multipart bodies
    filter_backends = []  # nothing selects rows but the signed-in user
    throttle_scope = "workspace_create"

    def get_queryset(self):
        return active_workspaces(self.request.user)

    def get_throttles(self):
        # Only creation is throttled (per account). Reading stays unthrottled, and while creation
        # is switched off nothing is counted, so the 404 reveals nothing.
        if self.request.method == "POST" and settings.WORKSPACE_CREATION_ENABLED:
            return [ScopedRateThrottle()]
        return []

    def handle_exception(self, exc):
        if isinstance(exc, ProvisioningError):
            if exc.code == "workspace_creation_disabled":
                exc = NotFound()
            else:
                forbidden = exc.code in WORKSPACE_FORBIDDEN
                http = status.HTTP_403_FORBIDDEN if forbidden else status.HTTP_400_BAD_REQUEST
                body = {"detail": exc.message, "code": exc.code}
                fields = getattr(exc, "fields", ())
                if fields:
                    body["fields"] = list(fields)
                return Response(body, status=http)
        if isinstance(exc, Throttled):
            headers = {"Retry-After": str(int(exc.wait) + 1)} if exc.wait else {}
            return Response(
                {"detail": "Too many requests. Try again later.", "code": "throttled"},
                status=status.HTTP_429_TOO_MANY_REQUESTS, headers=headers,
            )
        return super().handle_exception(exc)

    @extend_schema(request=WorkspaceCreateSerializer, responses={201: WorkspaceSerializer})
    def post(self, request):
        if not settings.WORKSPACE_CREATION_ENABLED:
            raise NotFound()  # before reading the body or checking anything else
        name, timezone = _workspace_request(request.data)
        workspace = create_additional_workspace(request.user, name, timezone)
        created = active_workspaces(request.user).get(pk=workspace.membership.pk)  # the list's own shape
        return Response(WorkspaceSerializer(created).data, status=status.HTTP_201_CREATED)


def _workspace_request(data):
    """``name`` and optional ``timezone`` from a JSON object; any other key is refused, not ignored."""
    if not isinstance(data, dict):
        raise _RequestError("invalid_request", "Send a JSON object with name and, optionally, timezone.")
    unknown = sorted(set(data) - set(WORKSPACE_FIELDS))
    if unknown:
        raise _RequestError(
            "unknown_field", "Only name and timezone can be sent.", fields=[k[:64] for k in unknown[:20]]
        )
    timezone = data.get("timezone", "UTC")
    if not isinstance(timezone, str) or not timezone:
        raise _RequestError("invalid_timezone", "Enter a valid IANA time zone name.", fields=["timezone"])
    return data.get("name"), timezone


class _RequestError(ProvisioningError):
    def __init__(self, code, message, fields=()):
        super().__init__(code, message)
        self.fields = tuple(fields)
