import uuid

import pytest
from django.core.exceptions import ImproperlyConfigured
from rest_framework import serializers

from apps.accounts.models import JobRole
from apps.common.drf import CompanyScopedRelatedField

from .drf_support import GOOD_URLS, client_for, url

pytestmark = [pytest.mark.django_db, pytest.mark.urls(GOOD_URLS)]


def post(svc, who, payload, company=None):
    return client_for(svc[who].user).post(
        url("probe-related", company or svc["c1"]), payload, format="json"
    )


def test_own_company_object_is_accepted(svc, roles):
    r = post(svc, "user", {"job_role": str(roles["a_sales"].pk)})
    assert r.status_code == 200 and r.json()["job_role"] == str(roles["a_sales"].pk)


def test_foreign_object_gets_the_same_error_as_a_nonexistent_one(svc, roles):
    foreign = post(svc, "user", {"job_role": str(roles["b_secret"].pk)})
    missing_id = uuid.uuid4()
    missing = post(svc, "user", {"job_role": str(missing_id)})
    assert foreign.status_code == missing.status_code == 400
    norm = lambda r, pk: r.content.decode().replace(str(pk), "<pk>")  # noqa: E731
    assert norm(foreign, roles["b_secret"].pk) == norm(missing, missing_id)
    assert "does not exist" in foreign.content.decode()


def test_many_rejects_a_single_foreign_member_and_reveals_nothing(svc, roles):
    ok = post(svc, "user", {"job_role": str(roles["a_sales"].pk),
                            "job_roles": [str(roles["a_sales"].pk), str(roles["a_ops"].pk)]})
    assert ok.status_code == 200 and ok.json()["n"] == 2
    bad = post(svc, "user", {"job_role": str(roles["a_sales"].pk),
                             "job_roles": [str(roles["a_sales"].pk), str(roles["b_sales"].pk)]})
    assert bad.status_code == 400 and "does not exist" in bad.content.decode()


def test_null_malformed_and_missing_values(svc, roles):
    assert post(svc, "user", {"job_role": str(roles["a_sales"].pk), "optional": None}).status_code == 200
    assert post(svc, "user", {"job_role": "not-a-uuid"}).status_code == 400
    assert post(svc, "user", {}).status_code == 400
    assert post(svc, "user", {"job_role": True}).status_code == 400


def test_the_same_foreign_id_is_valid_in_its_own_company(svc, roles):
    r = client_for(svc["other"].user).post(
        url("probe-related", svc["c2"]), {"job_role": str(roles["b_secret"].pk)}, format="json"
    )
    assert r.status_code == 200


def test_choices_only_list_the_urls_company(svc, roles):
    r = client_for(svc["user"].user).get(url("probe-choices", svc["c1"]))
    assert r.status_code == 200
    assert set(r.json()) == {str(roles["a_sales"].pk), str(roles["a_ops"].pk)}


def test_permission_still_applies_before_the_related_field_is_reached(svc, roles):
    assert post(svc, "ro", {"job_role": str(roles["a_sales"].pk)}).status_code == 403  # needs leads.create
    assert post(svc, "other", {"job_role": str(roles["a_sales"].pk)}).status_code == 404


def test_field_without_request_context_fails_loudly(svc, roles):
    class S(serializers.Serializer):
        job_role = CompanyScopedRelatedField(queryset=JobRole.objects.all())

    serializer = S(data={"job_role": str(roles["a_sales"].pk)})  # no context
    with pytest.raises(ImproperlyConfigured):
        serializer.is_valid()


def test_company_lookup_argument_survives_many_true():
    field = CompanyScopedRelatedField(
        queryset=JobRole.objects.all(), many=True, company_lookup="company"
    )
    assert field.child_relation.company_lookup == "company"
