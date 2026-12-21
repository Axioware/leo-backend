"""Mounted under api/v1/auth/."""

from django.urls import path

from .views import (
    LoginView,
    LogoutView,
    MeView,
    MyWorkspacesView,
    PasswordChangeView,
    PasswordForgotView,
    PasswordResetView,
    RefreshView,
    RegisterCompleteView,
    RegisterView,
    ResendVerificationView,
    VerifyEmailView,
)

urlpatterns = [
    path("login/", LoginView.as_view(), name="auth-login"),
    path("refresh/", RefreshView.as_view(), name="auth-refresh"),
    path("logout/", LogoutView.as_view(), name="auth-logout"),
    path("password/forgot/", PasswordForgotView.as_view(), name="auth-password-forgot"),
    path("password/reset/", PasswordResetView.as_view(), name="auth-password-reset"),
    path("password/change/", PasswordChangeView.as_view(), name="auth-password-change"),
    path("verify-email/", VerifyEmailView.as_view(), name="auth-verify-email"),
    path("resend-verification/", ResendVerificationView.as_view(), name="auth-resend-verification"),
    path("register/", RegisterView.as_view(), name="auth-register"),
    path("register/complete/", RegisterCompleteView.as_view(), name="auth-register-complete"),
    path("me/", MeView.as_view(), name="auth-me"),
    path("me/workspaces/", MyWorkspacesView.as_view(), name="auth-me-workspaces"),
]
