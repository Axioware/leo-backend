from datetime import timedelta

import pytest
from django.conf import settings
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import User


def test_refresh_rotation_and_blacklisting_are_on():
    assert settings.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"] is True
    assert settings.SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"] is True
    assert "rest_framework_simplejwt.token_blacklist" in settings.INSTALLED_APPS
    assert settings.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"] == timedelta(minutes=15)
    assert settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"] == timedelta(days=7)


def test_the_lifetimes_of_the_email_tokens():
    assert settings.EMAIL_VERIFICATION_LIFETIME_HOURS == 24
    assert settings.PASSWORD_RESET_LIFETIME_MINUTES == 30


@pytest.mark.django_db
def test_a_used_refresh_token_is_rotated_and_cannot_be_used_again():
    user = User.objects.create_user(email="jwt@example.com", password="Sufficiently-long-9")
    old = str(RefreshToken.for_user(user))
    serializer = TokenRefreshSerializer(data={"refresh": old})
    assert serializer.is_valid(), serializer.errors
    new = serializer.validated_data["refresh"]
    assert new != old and "access" in serializer.validated_data
    with pytest.raises(TokenError):
        TokenRefreshSerializer(data={"refresh": old}).is_valid(raise_exception=True)
    again = TokenRefreshSerializer(data={"refresh": new})
    assert again.is_valid(), again.errors  # the rotated one works, once
