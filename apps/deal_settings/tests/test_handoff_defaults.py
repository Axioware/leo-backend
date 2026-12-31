"""
Stage D2.2c-3 H5: the company's hand-off defaults (default Dispo, default TC).

The model (one row per company, company-scoped, both optional); the settings API under
``settings.deals`` (read, set, clear, permissions, every eligibility rule, field errors, company
isolation); the Under Contract form's ``default`` (valid defaults only; the rest of the form
unchanged; Retail Listing unchanged; a default never fills a seat by itself); member removal (the
preview reports the defaults, the version covers them, the confirm clears them, other companies
untouched). Concurrency is PostgreSQL-only (``pg/test_pg_handoff_defaults.py``).
"""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator

from apps.access.models import MembershipPermission
from apps.access.tests.conftest import catalog, svc, world  # noqa: F401  (shared fixtures)
from apps.access.tests.drf_support import jwt_client
from apps.accounts.models import Company, CompanyMembership, JobRole
from apps.accounts.services import assign_job_role, ensure_default_job_roles, unassign_job_role
from apps.deal_settings import handoff
from apps.deal_settings.defaults import ensure_default_deal_types, ensure_default_move_options
from apps.deal_settings.models import DealType, HandoffDefaults
from apps.leads.models import Lead, LeadSeat
from apps.leads.tests.conftest import crm, post_lead  # noqa: F401  (shared fixtures)
from apps.members import removal
from apps.pipelines.models import Stage

pytestmark = pytest.mark.django_db


# --- fixtures and helpers ------------------------------------------------------------------------


def give(member, *slugs):
    for slug in slugs:
        assign_job_role(member, JobRole.objects.get(company=member.company, slug=slug))
    return member


@pytest.fixture
def hd(crm):
    s = crm
    for key in ("c1", "c2"):
        ensure_default_move_options(s[key])
        ensure_default_deal_types(s[key])
        ensure_default_job_roles(s[key])
    m = s["member"]
    s["dispo"] = give(m(s["c1"], "dispo@example.com", "user"), "operations")
    s["dispo2"] = give(m(s["c1"], "dispo2@example.com", "user"), "operations")
    s["coord"] = give(m(s["c1"], "coord@example.com", "user"), "tc")
    s["both"] = give(m(s["c1"], "both@example.com", "user"), "operations", "tc")
    s["ro_both"] = give(m(s["c1"], "ro-both@example.com", "read_only"), "operations", "tc")
    s["plain"] = m(s["c1"], "plain@example.com", "user")
    s["foreign_both"] = give(m(s["c2"], "foreign@example.com", "user"), "operations", "tc")
    s["foreign_admin"] = m(s["c2"], "foreign-admin@example.com", "admin")
    return s


def url(s, company="c1"):
    return reverse("settings-deals-handoff-defaults", kwargs={"company_id": s[company].pk})


def get(s, who="admin", company="c1"):
    return jwt_client(s[who].user).get(url(s, company))


def patch(s, body, who="admin", company="c1"):
    return jwt_client(s[who].user).patch(url(s, company), body, format="json")


def ids(**members):
    return {name: (None if m is None else str(m.pk)) for name, m in members.items()}


def field_errors(res):
    assert res.status_code == 400, res.json()
    assert res.json()["code"] == "handoff_defaults_invalid", res.json()
    return {name: [e["code"] for e in errors] for name, errors in res.json()["fields"].items()}


def row(s, company="c1"):
    return HandoffDefaults.objects.filter(company=s[company]).first()


def grant(s, who, code="settings.deals"):
    MembershipPermission.objects.create(membership=s[who], permission=s["catalog"][code], effect="grant")


def set_defaults(s, company="c1", dispo=None, tc=None):
    HandoffDefaults.objects.update_or_create(company=s[company], defaults={"dispo": dispo, "tc": tc})


def deactivate_account(member):
    member.user.is_active = False
    member.user.save(update_fields=["is_active"])


# --- model and integrity -------------------------------------------------------------------------


def test_one_defaults_row_per_company(hd):
    s = hd
    HandoffDefaults.objects.create(company=s["c1"], dispo=s["dispo"])
    with pytest.raises(IntegrityError), transaction.atomic():
        HandoffDefaults.objects.create(company=s["c1"], tc=s["coord"])
    HandoffDefaults.objects.create(company=s["c2"])  # another company has its own row
    assert HandoffDefaults.objects.count() == 2


def test_either_default_may_be_absent(hd):
    s = hd
    for dispo, tc in ((None, None), (s["dispo"], None), (None, s["coord"])):
        HandoffDefaults.objects.all().delete()
        saved = HandoffDefaults.objects.create(company=s["c1"], dispo=dispo, tc=tc)
        assert (saved.dispo_id, saved.tc_id) == (getattr(dispo, "pk", None), getattr(tc, "pk", None))


@pytest.mark.parametrize("name", ["dispo", "tc"])
def test_a_member_of_another_company_is_refused_by_the_model(hd, name):
    s = hd
    with pytest.raises(ValidationError) as caught:
        HandoffDefaults(company=s["c1"], **{name: s["foreign_both"]}).save()
    assert caught.value.code == "cross_company"
    assert not HandoffDefaults.objects.exists()


def test_the_company_is_taken_from_the_member_when_unset(hd):
    s = hd
    saved = HandoffDefaults(dispo=s["dispo"])
    saved.save()
    assert saved.company_id == s["c1"].pk


# --- settings API: read ------------------------------------------------------------------------


def test_no_row_reads_as_both_absent_and_creates_nothing(hd):
    s = hd
    res = get(s)
    assert res.status_code == 200 and res["Cache-Control"] == "no-store"
    assert res.json() == {"dispo": None, "tc": None}
    assert not HandoffDefaults.objects.exists()


def test_the_read_shows_each_default_with_its_eligibility(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    assert get(s).json() == {
        "dispo": {"id": str(s["dispo"].pk), "label": "dispo@example.com", "eligible": True},
        "tc": {"id": str(s["coord"].pk), "label": "coord@example.com", "eligible": True},
    }
    unassign_job_role(s["coord"], JobRole.objects.get(company=s["c1"], slug="tc"))
    assert get(s).json()["tc"] == {"id": str(s["coord"].pk), "label": "coord@example.com", "eligible": False}


# --- settings API: write -----------------------------------------------------------------------


def test_an_admin_sets_both_defaults(hd):
    s = hd
    res = patch(s, ids(dispo=s["dispo"], tc=s["coord"]))
    assert res.status_code == 200, res.json()
    assert res.json()["dispo"]["id"] == str(s["dispo"].pk) and res.json()["tc"]["id"] == str(s["coord"].pk)
    assert (row(s).dispo_id, row(s).tc_id) == (s["dispo"].pk, s["coord"].pk)


def test_one_field_changes_only_that_default(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    assert patch(s, ids(tc=s["both"])).status_code == 200
    assert (row(s).dispo_id, row(s).tc_id) == (s["dispo"].pk, s["both"].pk)
    assert patch(s, ids(dispo=s["dispo2"])).status_code == 200
    assert (row(s).dispo_id, row(s).tc_id) == (s["dispo2"].pk, s["both"].pk)


def test_null_clears_a_default(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    res = patch(s, {"dispo": None})
    assert res.status_code == 200 and res.json()["dispo"] is None
    assert (row(s).dispo_id, row(s).tc_id) == (None, s["coord"].pk)


def test_clearing_absent_defaults_creates_no_row(hd):
    s = hd
    res = patch(s, {"dispo": None, "tc": None})
    assert res.status_code == 200 and res.json() == {"dispo": None, "tc": None}
    assert not HandoffDefaults.objects.exists()


def test_an_unchanged_value_writes_nothing(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"])
    before = row(s).updated_at
    assert patch(s, ids(dispo=s["dispo"])).status_code == 200
    assert row(s).updated_at == before


def test_one_member_may_be_both_defaults(hd):
    s = hd
    assert patch(s, ids(dispo=s["both"], tc=s["both"])).status_code == 200
    assert (row(s).dispo_id, row(s).tc_id) == (s["both"].pk, s["both"].pk)


def test_an_empty_body_changes_nothing(hd):
    s = hd
    res = patch(s, {})
    assert res.status_code == 200 and res.json() == {"dispo": None, "tc": None}
    assert not HandoffDefaults.objects.exists()


# --- settings API: permissions -----------------------------------------------------------------


@pytest.mark.parametrize("who", ["user", "ro"])
def test_members_without_settings_deals_cannot_read_or_change(hd, who):
    s = hd
    assert get(s, who).status_code == 403
    assert patch(s, ids(dispo=s["dispo"]), who).status_code == 403
    assert not HandoffDefaults.objects.exists()


def test_a_user_granted_settings_deals_may_read_and_change(hd):
    s = hd
    grant(s, "user")
    assert get(s, "user").status_code == 200
    assert patch(s, ids(tc=s["coord"]), "user").status_code == 200
    assert row(s).tc_id == s["coord"].pk


def test_another_settings_permission_does_not_open_it(hd):
    s = hd
    grant(s, "user", "settings.pipelines")
    assert patch(s, ids(tc=s["coord"]), "user").status_code == 403


def test_a_revoked_grant_is_seen_by_the_write(hd, monkeypatch):
    """The write re-reads the actor's permissions under the company lock (not the request's copy)."""
    s = hd
    grant(s, "user")
    real = handoff._reauthorize

    def revoke_then_check(actor, company_id):
        MembershipPermission.objects.filter(membership=s["user"]).delete()
        return real(actor, company_id)

    monkeypatch.setattr(handoff, "_reauthorize", revoke_then_check)
    res = patch(s, ids(tc=s["coord"]), "user")
    assert res.status_code == 403 and res.json()["code"] == "not_authorized"
    assert not HandoffDefaults.objects.exists()


def test_a_suspended_company_is_refused(hd):
    s = hd
    Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED)
    assert patch(s, ids(tc=s["coord"])).status_code == 403
    assert not HandoffDefaults.objects.exists()


def test_the_service_refuses_a_company_suspended_after_the_request_began(hd):
    """The service reads the status from the locked company row (a suspension committed while it waited)."""
    from apps.access.actors import Actor
    from apps.access.exceptions import AccessDenied
    from apps.access.resolver import get_effective

    s = hd
    effective = get_effective(s["admin"])  # what the request computed before the suspension
    Company.objects.filter(pk=s["c1"].pk).update(status=Company.Status.SUSPENDED)
    with pytest.raises(AccessDenied) as caught:
        handoff.update_defaults(Actor.api(s["admin"]), s["c1"].pk, effective, {"tc": s["coord"].pk})
    assert caught.value.code == "company_suspended"
    assert not HandoffDefaults.objects.exists()


def test_the_ordinary_seat_endpoints_stay_admin_only_for_a_settings_deals_holder(hd):
    s = hd
    grant(s, "user")
    lead = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()["id"]
    seat_url = reverse("lead-seat", kwargs={"company_id": s["c1"].pk, "lead_id": lead, "role": "tc"})
    res = jwt_client(s["user"].user).put(seat_url, {"expected_version": 1, "membership": str(s["coord"].pk)}, format="json")
    assert res.status_code == 403


# --- settings API: eligibility -----------------------------------------------------------------


def test_another_companys_member_is_never_accepted(hd):
    s = hd
    assert field_errors(patch(s, ids(dispo=s["foreign_both"], tc=s["foreign_both"]))) == {
        "dispo": ["seat_holder_not_found"], "tc": ["seat_holder_not_found"],
    }
    assert not HandoffDefaults.objects.exists()


@pytest.mark.parametrize("status", ["pending", "removed"])
def test_a_membership_that_is_not_active_is_refused(hd, status):
    s = hd
    CompanyMembership.objects.filter(pk=s["dispo"].pk).update(status=status)
    assert field_errors(patch(s, ids(dispo=s["dispo"]))) == {"dispo": ["seat_holder_not_found"]}


def test_a_disabled_account_is_refused(hd):
    s = hd
    deactivate_account(s["coord"])
    assert field_errors(patch(s, ids(tc=s["coord"]))) == {"tc": ["seat_holder_not_found"]}


def test_an_unknown_member_is_refused(hd):
    s = hd
    assert field_errors(patch(s, {"tc": str(uuid.uuid4())})) == {"tc": ["seat_holder_not_found"]}


def test_a_read_only_member_is_refused_even_with_both_job_roles(hd):
    s = hd
    assert field_errors(patch(s, ids(dispo=s["ro_both"], tc=s["ro_both"]))) == {
        "dispo": ["seat_holder_read_only"], "tc": ["seat_holder_read_only"],
    }


def test_a_member_without_the_job_role_is_ineligible(hd):
    s = hd
    assert field_errors(patch(s, ids(dispo=s["plain"], tc=s["plain"]))) == {
        "dispo": ["seat_holder_ineligible"], "tc": ["seat_holder_ineligible"],
    }


def test_a_deactivated_job_role_is_ineligible(hd):
    s = hd
    JobRole.objects.filter(company=s["c1"], slug="operations").update(is_active=False)
    assert field_errors(patch(s, ids(dispo=s["dispo"]))) == {"dispo": ["seat_holder_ineligible"]}


def test_dispo_and_tc_eligibility_are_independent(hd):
    s = hd
    # the TC-only member is refused as Dispo; the Operations-only member is refused as TC
    assert field_errors(patch(s, ids(dispo=s["coord"], tc=s["dispo"]))) == {
        "dispo": ["seat_holder_ineligible"], "tc": ["seat_holder_ineligible"],
    }
    assert field_errors(patch(s, ids(dispo=s["coord"], tc=s["coord"]))) == {"dispo": ["seat_holder_ineligible"]}
    assert not HandoffDefaults.objects.exists()  # one refused field: nothing is written
    assert patch(s, ids(dispo=s["dispo"], tc=s["coord"])).status_code == 200


@pytest.mark.parametrize("value", ["not-a-uuid", 123, True, {"id": "x"}, ["x"], ""])
def test_a_malformed_id_is_a_field_error(hd, value):
    s = hd
    assert field_errors(patch(s, {"dispo": value})) == {"dispo": ["invalid"]}


def test_an_unknown_field_and_a_non_object_body_are_refused(hd):
    s = hd
    res = patch(s, {"dispo": None, "manager": None})
    assert res.status_code == 400 and res.json()["code"] == "unknown_field"
    res = patch(s, ["dispo"])
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


def test_a_non_json_body_is_415(hd):
    s = hd
    res = jwt_client(s["admin"].user).patch(url(s), "dispo=x", content_type="application/x-www-form-urlencoded")
    assert res.status_code == 415


# --- company isolation -------------------------------------------------------------------------


def test_companies_are_isolated(hd):
    s = hd
    assert get(s, "foreign_admin").status_code == 404  # c2's Admin is not a member of c1
    assert patch(s, ids(tc=s["coord"]), "foreign_admin").status_code == 404
    assert patch(s, ids(dispo=s["foreign_both"], tc=s["foreign_both"]), "foreign_admin", "c2").status_code == 200
    assert patch(s, ids(dispo=s["dispo"], tc=s["coord"])).status_code == 200
    assert (row(s, "c2").dispo_id, row(s, "c2").tc_id) == (s["foreign_both"].pk, s["foreign_both"].pk)
    assert get(s, "foreign_admin", "c2").json()["dispo"]["id"] == str(s["foreign_both"].pk)


# --- the Under Contract form -------------------------------------------------------------------


def forms(s, who="admin"):
    res = jwt_client(s[who].user).get(reverse("move-forms", kwargs={"company_id": s["c1"].pk}))
    assert res.status_code == 200, res.json()
    return {g["key"]: g for g in res.json()["gates"]}


def uc_fields(s, who="admin"):
    return {f["name"]: f for f in forms(s, who)["under_contract"]["form"]["fields"]}


def test_valid_defaults_are_preselected(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    fields = uc_fields(s, "user")  # any member who may read move forms sees them
    assert fields["dispo"]["default"] == str(s["dispo"].pk)
    assert fields["tc"]["default"] == str(s["coord"].pk)
    assert fields["dispo"]["default"] in {o["id"] for o in fields["dispo"]["options"]}


def test_no_defaults_row_gives_null_defaults(hd):
    s = hd
    fields = uc_fields(s)
    assert fields["dispo"]["default"] is None and fields["tc"]["default"] is None


@pytest.mark.parametrize("break_it", ["job_role", "role_deactivated", "read_only", "account", "removed"])
def test_an_ineligible_default_is_not_exposed(hd, break_it):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    if break_it == "job_role":
        unassign_job_role(s["dispo"], JobRole.objects.get(company=s["c1"], slug="operations"))
    elif break_it == "role_deactivated":
        JobRole.objects.filter(company=s["c1"], slug="operations").update(is_active=False)
    elif break_it == "read_only":
        CompanyMembership.objects.filter(pk=s["dispo"].pk).update(access_level="read_only")
    elif break_it == "account":
        deactivate_account(s["dispo"])
    else:
        CompanyMembership.objects.filter(pk=s["dispo"].pk).update(status="removed")
    fields = uc_fields(s)
    assert fields["dispo"]["default"] is None
    assert fields["tc"]["default"] == str(s["coord"].pk)  # the other default is unaffected
    assert row(s).dispo_id == s["dispo"].pk  # ignored, not deleted


def test_defaults_change_nothing_else_in_the_forms(hd):
    s = hd
    before = forms(s)
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    after = forms(s)
    for key in before:
        if key != "under_contract":
            assert after[key] == before[key]
    for b, a in zip(before["under_contract"]["form"]["fields"], after["under_contract"]["form"]["fields"]):
        assert {k: v for k, v in a.items() if k != "default"} == {k: v for k, v in b.items() if k != "default"}
        if a["name"] not in ("dispo", "tc"):
            assert a["default"] is None
    deal_types = after["under_contract"]["form"]["fields"][0]
    assert deal_types["name"] == "deal_type" and deal_types["default"] is None
    assert [o["key"] for o in deal_types["options"]] == list(
        DealType.objects.filter(company=s["c1"], is_enabled=True, removed_at__isnull=True)
        .order_by("position", "label", "key").values_list("key", flat=True)
    )


def test_the_query_counts(hd, django_assert_max_num_queries):
    """Measured on SQLite. The move-form read is flat whether or not a defaults row exists."""
    s = hd
    client = jwt_client(s["admin"].user)
    forms_url = reverse("move-forms", kwargs={"company_id": s["c1"].pk})
    with django_assert_max_num_queries(10):  # authentication and tenant, then the D2.2c-1 read + the defaults row
        client.get(forms_url)
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    with django_assert_max_num_queries(10):
        client.get(forms_url)
    with django_assert_max_num_queries(8):  # authentication and tenant, row, members, two eligibility checks
        client.get(url(s))


def handoff_form(s, key, **changes):
    base = {"gate": "under_contract", "deal_type": str(DealType.objects.get(company=s["c1"], key=key).pk),
            "projected_fee": "1000", "tc": str(s["coord"].pk)}
    base["listed_at" if key == "retail_listing" else "contract_price"] = "100000"
    base.update(changes)
    return base


def move(s, lead_id, form):
    target = Stage.objects.get(company=s["c1"], board__key="under_contract", key="under_contract")
    return jwt_client(s["admin"].user).post(
        reverse("lead-move", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id}),
        {"expected_version": Lead.objects.get(pk=lead_id).version, "board": str(target.board_id),
         "stage": str(target.pk), "form": form}, format="json",
    )


def test_retail_listing_still_allows_no_dispo_and_a_default_fills_no_seat(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    lead = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()["id"]
    res = move(s, lead, handoff_form(s, "retail_listing"))
    assert res.status_code == 200, res.json()
    seats = dict(LeadSeat.objects.filter(lead_id=lead).values_list("role", "membership_id"))
    assert "operations" not in seats and seats["tc"] == s["coord"].pk


def test_a_contract_type_still_requires_a_submitted_dispo_with_a_default_set(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    lead = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()["id"]
    res = move(s, lead, handoff_form(s, "cash"))
    assert res.status_code == 400 and res.json()["fields"] == {"dispo": [{"code": "required"}]}
    assert Lead.objects.get(pk=lead).version == 1


def test_an_operations_origin_move_stays_ordinary(hd):
    """H5 changes nothing about who meets the gate: the hint for an Operations-origin move is unchanged."""
    from apps.leads import gates

    assert gates.gate_into("under_contract", "under_contract", cross_board=True, from_kind="operations") is not gates.UNDER_CONTRACT


# --- member removal ---------------------------------------------------------------------------


def removal_url(s, member):
    return reverse("member-removal", kwargs={"company_id": s["c1"].pk, "membership_id": member.pk})


def preview(s, member):
    res = jwt_client(s["admin"].user).get(removal_url(s, member))
    assert res.status_code == 200, res.json()
    return res.json()


def confirm(s, member, version):
    return jwt_client(s["admin"].user).post(removal_url(s, member), {"expected_version": version}, format="json")


@pytest.mark.parametrize(
    "configured, expected",
    [({"dispo": "both"}, ["dispo"]), ({"tc": "both"}, ["tc"]), ({"dispo": "both", "tc": "both"}, ["dispo", "tc"]),
     ({"dispo": "dispo", "tc": "coord"}, [])],
)
def test_the_preview_reports_the_defaults_the_member_is_configured_as(hd, configured, expected):
    s = hd
    set_defaults(s, **{name: s[who] for name, who in configured.items()})
    assert preview(s, s["both"])["holdings"]["handoff_defaults"] == expected


def test_the_removal_version_covers_the_defaults(hd):
    s = hd
    before = preview(s, s["both"])["version"]
    set_defaults(s, tc=s["both"])
    after = preview(s, s["both"])["version"]
    assert before != after
    res = confirm(s, s["both"], before)
    assert res.status_code == 409 and res.json()["code"] == "stale_removal_plan"
    assert row(s).tc_id == s["both"].pk  # rolled back: still the default
    assert CompanyMembership.objects.get(pk=s["both"].pk).status == "active"


def test_removal_clears_both_defaults_and_reports_it(hd):
    s = hd
    set_defaults(s, dispo=s["both"], tc=s["both"])
    set_defaults(s, "c2", dispo=s["foreign_both"], tc=s["foreign_both"])
    res = confirm(s, s["both"], preview(s, s["both"])["version"])
    assert res.status_code == 200, res.json()
    assert res.json()["handoff_defaults_cleared"] == ["dispo", "tc"]
    assert (row(s).dispo_id, row(s).tc_id) == (None, None)
    assert (row(s, "c2").dispo_id, row(s, "c2").tc_id) == (s["foreign_both"].pk, s["foreign_both"].pk)


def test_removal_clears_only_the_defaults_naming_the_member(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    res = confirm(s, s["coord"], preview(s, s["coord"])["version"])
    assert res.status_code == 200 and res.json()["handoff_defaults_cleared"] == ["tc"]
    assert (row(s).dispo_id, row(s).tc_id) == (s["dispo"].pk, None)


def test_removing_a_member_who_is_nobodys_default_writes_no_defaults(hd):
    s = hd
    set_defaults(s, dispo=s["dispo"], tc=s["coord"])
    before = row(s).updated_at
    res = confirm(s, s["plain"], preview(s, s["plain"])["version"])
    assert res.status_code == 200 and res.json()["handoff_defaults_cleared"] == []
    assert row(s).updated_at == before


def test_a_failed_removal_keeps_the_defaults(hd, monkeypatch):
    s = hd
    set_defaults(s, dispo=s["both"], tc=s["both"])
    version = preview(s, s["both"])["version"]

    def boom(*args, **kwargs):
        raise RuntimeError("after clearing")

    real_clear = handoff.clear_member

    def clear_then_fail(*args, **kwargs):
        real_clear(*args, **kwargs)
        boom()

    monkeypatch.setattr(handoff, "clear_member", clear_then_fail)
    client = jwt_client(s["admin"].user)
    client.raise_request_exception = False
    res = client.post(removal_url(s, s["both"]), {"expected_version": version}, format="json")
    assert res.status_code == 500
    assert (row(s).dispo_id, row(s).tc_id) == (s["both"].pk, s["both"].pk)
    assert CompanyMembership.objects.get(pk=s["both"].pk).status == "active"


def test_a_removed_member_cannot_be_set_as_a_default_again(hd):
    s = hd
    assert confirm(s, s["dispo"], preview(s, s["dispo"])["version"]).status_code == 200
    assert field_errors(patch(s, ids(dispo=s["dispo"]))) == {"dispo": ["seat_holder_not_found"]}


def test_the_service_holdings_and_version_agree(hd):
    s = hd
    set_defaults(s, dispo=s["both"])
    target = removal.removable_member(s["c1"].pk, s["both"].pk)
    held = removal.holdings(target)
    assert held["handoff_defaults"] == ["dispo"]
    assert preview(s, s["both"])["version"] == removal.removal_version(target, held)


# --- OpenAPI -------------------------------------------------------------------------------------


def test_the_schema_documents_the_endpoint_and_the_form_default():
    schema = SchemaGenerator().get_schema(request=None, public=True)
    path = "/api/v1/companies/{company_id}/settings/deals/handoff-defaults/"
    assert set(schema["paths"][path]) >= {"get", "patch"}
    components = schema["components"]["schemas"]
    assert set(components["HandoffDefaults"]["properties"]) == {"dispo", "tc"}
    assert "default" in components["MoveFormField"]["properties"]
    assert "handoff_defaults" in components["Holdings"]["properties"]
    assert "handoff_defaults_cleared" in components["RemovalResult"]["properties"]
