import time

from django.urls import reverse
from rest_framework.test import APIClient

PASSWORD = "Sufficiently-long-9x"
_ip = iter(range(1, 10_000))


def fresh_ip():
    n = next(_ip)
    return f"10.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}"


def post(name, data=None, ip=None, **headers):
    return APIClient().post(reverse(name), data or {}, format="json", REMOTE_ADDR=ip or fresh_ip(), **headers)


def login(email, password=PASSWORD, ip=None):
    return post("auth-login", {"email": email, "password": password}, ip=ip)


def tokens_for(email, password=PASSWORD):
    response = login(email, password)
    assert response.status_code == 200, response.content
    return response.json()


def bearer(access):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def now():
    return int(time.time())
