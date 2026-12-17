import pytest
from django.core.exceptions import ImproperlyConfigured
from rest_framework.exceptions import NotFound
from rest_framework.test import APIClient

from apps.accounts.models import CompanyMembership, JobRole, MembershipJobRole
from apps.common.drf import IsActiveCompanyMember, validate_company_lookup

from .drf_support import BAD_URLS, GOOD_URLS, client_for, url

pytestmark = [pytest.mark.django_db]
good = pytest.mark.urls(GOOD_URLS)
bad = pytest.mark.urls(BAD_URLS)


def names(response):
    return sorted(r["name"] for r in response.json()["results"])


@good
def test_list_contains_only_the_urls_company_and_counts_only_its_rows(svc, roles):
    r = client_for(svc["user"].user).get(url("probe-job-roles-list", svc["c1"]))
    assert names(r) == ["Operations", "Sales"] and r.json()["count"] == 2
    r2 = client_for(svc["other"].user).get(url("probe-job-roles-list", svc["c2"]))
    assert names(r2) == ["Sales", "Secret"] and r2.json()["count"] == 2


@good
def test_foreign_objects_are_404_for_every_verb_and_stay_unchanged(svc, roles):
    c = client_for(svc["admin"].user)
    foreign = url("probe-job-roles-detail", svc["c1"], pk=roles["b_secret"].pk)
    assert c.get(foreign).status_code == 404
    assert c.patch(foreign, {"name": "Hacked"}, format="json").status_code == 404
    assert c.put(foreign, {"name": "Hacked", "slug": "hacked"}, format="json").status_code == 404
    assert c.delete(foreign).status_code == 404
    roles["b_secret"].refresh_from_db()
    assert roles["b_secret"].name == "Secret" and roles["b_secret"].company_id == svc["c2"].pk


@good
def test_a_foreign_object_looks_exactly_like_a_missing_one(svc, roles):
    import uuid

    c = client_for(svc["admin"].user)
    foreign = c.get(url("probe-job-roles-detail", svc["c1"], pk=roles["b_secret"].pk))
    missing = c.get(url("probe-job-roles-detail", svc["c1"], pk=uuid.uuid4()))
    assert foreign.status_code == missing.status_code == 404 and foreign.content == missing.content


@good
def test_query_parameters_cannot_widen_the_scope(svc, roles):
    c = client_for(svc["user"].user)
    other = svc["c2"].pk
    for query in (f"?company={other}", f"?company_id={other}", "?search=Secret",
                  f"?company__id={other}", "?ordering=-company"):
        r = c.get(url("probe-job-roles-list", svc["c1"]) + query)
        assert r.status_code == 200 and "Secret" not in names(r), query
    assert names(c.get(url("probe-job-roles-list", svc["c1"]) + "?is_active=true")) == ["Operations", "Sales"]


@good
def test_custom_actions_using_the_scope_helper_are_scoped(svc, roles):
    r = client_for(svc["user"].user).get(url("probe-job-roles-names", svc["c1"]))
    assert r.status_code == 200 and r.json() == ["Operations", "Sales"]


@good
def test_a_view_overriding_get_queryset_unscoped_is_still_scoped(svc, roles):
    c = client_for(svc["admin"].user)
    r = c.get(url("probe-overridden-list", svc["c1"]))
    assert names(r) == ["Operations", "Sales"]
    assert c.get(url("probe-overridden-detail", svc["c1"], pk=roles["b_secret"].pk)).status_code == 404
    assert c.delete(url("probe-overridden-detail", svc["c1"], pk=roles["b_secret"].pk)).status_code == 404
    assert JobRole.objects.filter(pk=roles["b_secret"].pk).exists()


@good
def test_create_takes_the_company_from_the_url_not_the_body(svc, roles):
    c = client_for(svc["user"].user)
    r = c.post(
        url("probe-job-roles-list", svc["c1"]),
        {"name": "Fresh", "slug": "fresh", "company": str(svc["c2"].pk), "company_id": str(svc["c2"].pk)},
        format="json",
    )
    assert r.status_code == 201
    assert JobRole.objects.get(slug="fresh").company_id == svc["c1"].pk


@good
def test_a_member_of_one_company_cannot_create_in_another(svc, roles):
    r = client_for(svc["user"].user).post(
        url("probe-job-roles-list", svc["c2"]), {"name": "Evil", "slug": "evil"}, format="json"
    )
    assert r.status_code == 404 and not JobRole.objects.filter(slug="evil").exists()


@good
def test_scoping_through_a_declared_lookup(svc):
    r = client_for(svc["user"].user).get(url("probe-members-list", svc["c1"]))
    ids = set(r.json())
    assert str(svc["other"].pk) not in ids and str(svc["user"].pk) in ids
    assert ids == {str(m.pk) for m in CompanyMembership.objects.filter(company=svc["c1"])}


# --- lookup validation (fail closed) ---------------------------------------------

@pytest.mark.parametrize(
    "model,lookup",
    [(JobRole, "company_id"), (JobRole, "company"), (CompanyMembership, "company_id"),
     (MembershipJobRole, "membership__company_id"), (MembershipJobRole, "job_role__company")],
)
def test_valid_lookups(model, lookup):
    validate_company_lookup(model, lookup)


@pytest.mark.parametrize(
    "model,lookup",
    [(JobRole, "nope"), (JobRole, "name"), (JobRole, ""), (JobRole, "pk"),
     (MembershipJobRole, "membership"), (MembershipJobRole, "membership__user"),
     (MembershipJobRole, "created_at__company_id"), (JobRole, "company__name")],
)
def test_invalid_lookups_raise(model, lookup):
    with pytest.raises(ImproperlyConfigured):
        validate_company_lookup(model, lookup)


@good
def test_company_model_itself_may_scope_on_pk():
    from apps.accounts.models import Company

    validate_company_lookup(Company, "pk")


@bad
@pytest.mark.parametrize("path", ["bad-lookup", "no-company"])
def test_views_with_a_bad_lookup_or_no_company_fail_loudly(svc, path):
    with pytest.raises(ImproperlyConfigured):
        client_for(svc["admin"].user).get(f"/companies/{svc['c1'].pk}/{path}/")


@bad
def test_serializer_that_would_accept_a_company_fails_loudly(svc, roles):
    with pytest.raises(ImproperlyConfigured):
        client_for(svc["admin"].user).post(
            f"/companies/{svc['c1'].pk}/writable-company/",
            {"name": "X", "slug": "x", "company": str(svc["c2"].pk)}, format="json",
        )


# --- defence in depth on objects ----------------------------------------------------

class _FakeView:
    company_lookup = "company_id"
    kwargs = {}


def test_object_permission_rejects_an_object_of_another_company(svc, roles, rf):
    from rest_framework.request import Request

    request = Request(rf.get("/"))
    request.user = svc["user"].user
    view = _FakeView()
    view.kwargs = {"company_id": svc["c1"].pk}
    perm = IsActiveCompanyMember()
    assert perm.has_object_permission(request, view, roles["a_sales"]) is True
    with pytest.raises(NotFound):
        perm.has_object_permission(request, view, roles["b_sales"])


def test_object_permission_fails_loudly_when_the_lookup_cannot_be_read(svc, rf):
    from rest_framework.request import Request

    request = Request(rf.get("/"))
    request.user = svc["user"].user
    view = _FakeView()
    view.kwargs = {"company_id": svc["c1"].pk}
    with pytest.raises(ImproperlyConfigured):
        IsActiveCompanyMember().has_object_permission(request, view, object())
