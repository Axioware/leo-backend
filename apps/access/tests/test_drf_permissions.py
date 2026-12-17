import pytest
from django.core.exceptions import ImproperlyConfigured

from apps.access import registry
from apps.access.models import MembershipPermission
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role

from .drf_support import BAD_URLS, GOOD_URLS, client_for, jwt_client, url

pytestmark = [pytest.mark.django_db]
good = pytest.mark.urls(GOOD_URLS)
bad = pytest.mark.urls(BAD_URLS)


def grant(svc, who, code, effect="grant", value=""):
    return MembershipPermission.objects.create(
        membership=svc[who], permission=svc["catalog"][code], effect=effect, value=value
    )


def new_role(n="Extra"):
    return {"name": n, "slug": n.lower()}


# --- baseline matrix over the CRUD stand-in ----------------------------------

@good
@pytest.mark.parametrize(
    "who,list_,create,delete",
    [("admin", 200, 201, 204), ("user", 200, 201, 403), ("ro", 200, 403, 403)],
)
def test_baseline_per_access_level(svc, roles, who, list_, create, delete):
    c = client_for(svc[who].user)
    assert c.get(url("probe-job-roles-list", svc["c1"])).status_code == list_
    assert c.post(url("probe-job-roles-list", svc["c1"]), new_role(), format="json").status_code == create
    assert c.delete(url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)).status_code == delete


@good
def test_grants_and_denies_change_what_a_user_can_do(svc, roles):
    c = client_for(svc["user"].user)
    detail = url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)
    assert c.delete(detail).status_code == 403
    grant(svc, "user", "leads.delete")
    assert c.delete(detail).status_code == 204
    grant(svc, "user", "leads.create", "deny")
    assert c.post(url("probe-job-roles-list", svc["c1"]), new_role(), format="json").status_code == 403


@good
def test_read_only_clamp_beats_a_stored_grant_through_the_api(svc, roles):
    grant(svc, "ro", "leads.create")
    grant(svc, "ro", "leads.delete")
    c = client_for(svc["ro"].user)
    assert c.post(url("probe-job-roles-list", svc["c1"]), new_role(), format="json").status_code == 403
    assert c.delete(url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)).status_code == 403


@good
def test_job_roles_never_grant_permissions(svc, roles):
    for slug, name in JobRole.DEFAULT_ROLES:
        role = JobRole.objects.get_or_create(company=svc["c1"], slug=slug, defaults={"name": name})[0]
        assign_job_role(svc["user"], role)
    assert svc["user"].job_roles.count() == 7
    c = client_for(svc["user"].user)
    assert c.delete(url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)).status_code == 403
    assert c.get(url("probe-scope-level", svc["c1"])).status_code == 403


# --- the leads.scope correction ----------------------------------------------

@good
def test_a_user_with_scope_own_can_edit_edit_is_not_gated_on_scope_all(svc, roles):
    """Company isolation and lead ownership are separate layers: scope is NOT checked on edit."""
    c = client_for(svc["user"].user)
    detail = url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)
    r = c.patch(detail, {"name": "Operations Renamed"}, format="json")
    assert r.status_code == 200 and r.json()["name"] == "Operations Renamed"
    assert c.put(
        detail, {"name": "Ops", "slug": "ops", "is_active": True}, format="json"
    ).status_code == 200
    assert c.post(url("probe-scope-level", svc["c1"]), {}, format="json").status_code == 200  # leads.edit only


@good
def test_choice_requirement_leads_scope_all_is_enforced_where_declared(svc):
    c = client_for(svc["user"].user)
    assert c.get(url("probe-scope-level", svc["c1"])).status_code == 403  # scope own
    grant(svc, "user", "leads.scope", value="all")
    assert c.get(url("probe-scope-level", svc["c1"])).status_code == 200
    assert client_for(svc["admin"].user).get(url("probe-scope-level", svc["c1"])).status_code == 200
    assert client_for(svc["ro"].user).get(url("probe-scope-level", svc["c1"])).status_code == 200  # RO default all


@good
def test_all_of_requirements_apply_to_every_method_and_every_item_must_hold(svc):
    all_of = url("probe-all-of", svc["c1"])
    assert client_for(svc["user"].user).get(all_of).status_code == 200
    assert client_for(svc["user"].user).put(all_of, {}, format="json").status_code == 200
    # Read Only holds leads.view but not leads.edit: a list means ALL, on every method
    assert client_for(svc["ro"].user).get(all_of).status_code == 403
    assert client_for(svc["ro"].user).put(all_of, {}, format="json").status_code == 403
    grant(svc, "user", "leads.edit", "deny")
    assert client_for(svc["user"].user).get(all_of).status_code == 403


@good
def test_member_only_endpoint_admits_every_active_member(svc):
    for who in ("admin", "user", "ro", "manager"):
        assert client_for(svc[who].user).get(url("probe-member-only", svc["c1"])).status_code == 200


@good
def test_head_uses_the_get_requirement_and_options_needs_membership_only(svc):
    path = url("probe-scope-level", svc["c1"])
    assert client_for(svc["user"].user).head(path).status_code == 403
    assert client_for(svc["admin"].user).head(path).status_code == 200
    assert client_for(svc["user"].user).options(path).status_code == 405


# --- generic denial -----------------------------------------------------------

@good
def test_permission_denial_is_generic_and_names_nothing(svc, roles):
    r = client_for(svc["user"].user).delete(url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk))
    assert r.status_code == 403
    text = r.content.decode()
    assert "leads" not in text and "delete" not in text.lower().replace("do not have permission to perform this action", "")
    assert r.data["detail"].code == "permission_denied"


@good
def test_strangers_get_404_not_403_even_for_forbidden_actions(svc, roles):
    r = client_for(svc["other"].user).delete(url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk))
    assert r.status_code == 404


# --- no caching ---------------------------------------------------------------

@good
def test_permission_changes_apply_on_the_very_next_request(svc, roles):
    c = jwt_client(svc["user"].user)
    detail = url("probe-job-roles-detail", svc["c1"], pk=roles["a_ops"].pk)
    row = grant(svc, "user", "leads.delete")
    assert c.delete(detail).status_code == 204
    row.delete()
    other = url("probe-job-roles-detail", svc["c1"], pk=roles["a_sales"].pk)
    assert c.delete(other).status_code == 403
    CompanyMembership.objects.filter(pk=svc["user"].pk).update(access_level="admin")
    assert c.delete(other).status_code == 204
    CompanyMembership.objects.filter(pk=svc["user"].pk).update(access_level="read_only")
    assert c.get(url("probe-job-roles-list", svc["c1"])).status_code == 200
    assert c.post(url("probe-job-roles-list", svc["c1"]), new_role(), format="json").status_code == 403


@good
def test_query_counts_per_request(svc, django_assert_num_queries):
    path = url("probe-count", svc["c1"])
    with django_assert_num_queries(1):  # membership+company; Admin needs no override query
        assert client_for(svc["admin"].user).get(path).status_code == 200
    with django_assert_num_queries(2):  # + the override rows
        assert client_for(svc["user"].user).get(path).status_code == 200
    with django_assert_num_queries(2):
        assert client_for(svc["ro"].user).get(path).status_code == 200


@good
def test_list_endpoint_query_counts(svc, roles, django_assert_num_queries):
    path = url("probe-job-roles-list", svc["c1"])
    with django_assert_num_queries(3):  # tenant + page count + page rows
        assert client_for(svc["admin"].user).get(path).status_code == 200
    with django_assert_num_queries(4):  # + overrides
        assert client_for(svc["user"].user).get(path).status_code == 200


# --- fail loudly ----------------------------------------------------------------

def _get(svc, path, who="admin", method="get", **kw):
    return getattr(client_for(svc[who].user), method)(path, **kw)


@bad
def test_missing_permission_declaration_fails_loudly(svc):
    with pytest.raises(ImproperlyConfigured):
        _get(svc, f"/companies/{svc['c1'].pk}/no-declaration/")


@bad
def test_unknown_code_fails_loudly_not_as_a_denial(svc):
    with pytest.raises(registry.UnknownPermission):
        _get(svc, f"/companies/{svc['c1'].pk}/unknown-code/")


@bad
@pytest.mark.parametrize("path", ["bad-minimum", "minimum-on-boolean", "empty-list"])
def test_malformed_requirements_fail_loudly(svc, path):
    with pytest.raises(ImproperlyConfigured):
        _get(svc, f"/companies/{svc['c1'].pk}/{path}/")


@bad
def test_missing_action_entry_fails_loudly(svc, roles):
    base = f"/companies/{svc['c1'].pk}/missing-action/"
    assert _get(svc, base).status_code == 200  # declared
    with pytest.raises(ImproperlyConfigured):
        _get(svc, base, method="post", data=new_role(), format="json")


@bad
def test_stripping_the_permission_classes_fails_loudly(svc):
    with pytest.raises(ImproperlyConfigured):
        _get(svc, f"/companies/{svc['c1'].pk}/stripped/")


@bad
def test_a_company_view_routed_without_the_company_kwarg_fails_loudly(svc):
    with pytest.raises(ImproperlyConfigured):
        _get(svc, "/no-company-kwarg/")


@bad
def test_strangers_still_get_404_before_any_misconfiguration_surfaces(svc):
    r = client_for(svc["other"].user).get(f"/companies/{svc['c1'].pk}/no-declaration/")
    assert r.status_code == 404
