"""Shared helpers for the DRF tests."""

from datetime import timedelta

from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

GOOD_URLS = "apps.access.tests.probe.urls"
BAD_URLS = "apps.access.tests.probe.urls_bad"


def url(name, company, **kwargs):
    return reverse(name, kwargs={"company_id": company.pk, **kwargs})


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def jwt_client(user, *, expired=False, **extra):
    token = AccessToken.for_user(user)
    token["cv"] = user.credentials_version  # as real login tokens carry
    if expired:
        token.set_exp(lifetime=-timedelta(seconds=30))
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}", **extra)
    return client
