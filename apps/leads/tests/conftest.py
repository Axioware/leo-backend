"""Shared Stage L1a fixtures: the access ``world`` plus default boards and a vendor in each company."""

import pytest
from django.urls import reverse

from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.access.tests.drf_support import jwt_client
from apps.pipelines.defaults import ensure_default_boards
from apps.sources.models import Channel, Vendor


@pytest.fixture
def crm(world):
    s = world
    for key in ("c1", "c2"):
        ensure_default_boards(s[key])
        channel = Channel.objects.create(company=s[key], name="Direct Mail")
        s[f"{key}_vendor"] = Vendor.objects.create(company=s[key], channel=channel, name=f"Mailer {key}")
    s["user2"] = s["member"](s["c1"], "user2@example.com", "user")
    return s


def leads_url(s, company="c1"):
    return reverse("lead-list", kwargs={"company_id": s[company].pk})


def lead_url(s, lead, company="c1"):
    return reverse("lead-detail", kwargs={"company_id": s[company].pk, "lead_id": getattr(lead, "pk", lead)})


def api(s, who):
    return jwt_client(s[who].user)


def post_lead(s, who, company="c1", **body):
    body.setdefault("first_name", "Pat")
    return api(s, who).post(leads_url(s, company), body, format="json")
