"""
Stage D2.2c-3 H2: hand-off-only Dispo / TC seat authorization and job-role eligibility.

The HANDOFF context of ``seats`` lets an actor with ``leads.edit`` fill the Dispo (``operations``)
and TC (``tc``) seats as part of the Under Contract hand-off, with holders that have the seat's
active job role. It writes nothing in H2 (H3 calls it inside the hand-off transaction). Ordinary
seat assignment and clearing stay Admin-only, and no other seat gains anything.
"""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.access import resolver
from apps.access.exceptions import AccessDenied, AccessValidationError
from apps.access.models import MembershipPermission
from apps.accounts.models import CompanyMembership, JobRole
from apps.accounts.services import assign_job_role, ensure_default_job_roles
from apps.leads import seats, views
from apps.leads.models import Lead, LeadEvent, LeadSeat

from .conftest import api, post_lead

pytestmark = pytest.mark.django_db

DISPO, TC = "operations", "tc"
OTHER_SEATS = ["sales", "underwriter", "manager"]


def role(company, slug):
    return JobRole.objects.get(company=company, slug=slug)


def give(member, *slugs):
    for slug in slugs:
        assign_job_role(member, role(member.company, slug))
    return member


@pytest.fixture
def h2(crm):
    s = crm
    for key in ("c1", "c2"):
        ensure_default_job_roles(s[key])
    m = s["member"]
    s["dispo"] = give(m(s["c1"], "dispo@example.com", "user"), "operations")
    s["coord"] = give(m(s["c1"], "coord@example.com", "user"), "tc")
    s["both"] = give(m(s["c1"], "both@example.com", "user"), "operations", "tc")
    s["neither"] = give(m(s["c1"], "neither@example.com", "user"), "sales", "underwriter")
    s["ro_dispo"] = give(m(s["c1"], "ro-dispo@example.com", "read_only"), "operations", "tc")
    s["admin_dispo"] = give(m(s["c1"], "admin-dispo@example.com", "admin"), "operations")
    s["foreign_dispo"] = give(m(s["c2"], "foreign-dispo@example.com", "user"), "operations", "tc")
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()
    return s


def effective(member):
    return resolver.get_effective(CompanyMembership.objects.get(pk=member.pk))


def authorize(s, actor, seat):
    """The full H2 authorization path: request-time policy, then the database re-check."""
    seats.authorize(actor.pk, effective(actor), role=seat, context=seats.HANDOFF)
    seats.reauthorize(s["c1"].pk, actor.pk, role=seat, context=seats.HANDOFF)


def holder_code(s, seat, member, company="c1"):
    with pytest.raises(AccessValidationError) as caught:
        seats.handoff_holder(s[company].pk, seat, getattr(member, "pk", member))
    return caught.value


def api_answer(exc):
    """How the lead API reports this error (status, body): the shape H3's endpoint returns."""
    res = views._LeadErrorsMixin.handle_exception(object(), exc)
    return res.status_code, res.data


def nothing_written(s, before_events):
    assert dict(LeadSeat.objects.filter(lead_id=s["lead"]["id"]).values_list("role", "membership_id")) == {
        "sales": s["user"].pk,
    }
    assert LeadEvent.objects.count() == before_events
    assert Lead.objects.get(pk=s["lead"]["id"]).version == 1


# --- actor authorization -------------------------------------------------------------------


@pytest.mark.parametrize("who", ["user", "admin"])
@pytest.mark.parametrize("seat", [DISPO, TC])
def test_an_actor_with_leads_edit_is_authorized_for_the_handoff_seats(h2, who, seat):
    authorize(h2, h2[who], seat)  # a User (not Admin) passes through the hand-off path


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_read_only_actor_is_refused(h2, seat):
    with pytest.raises(AccessDenied) as caught:
        authorize(h2, h2["ro"], seat)
    assert caught.value.code == "not_authorized"
    assert api_answer(caught.value) == (403, {"detail": seats.HANDOFF_DENIED, "code": "not_authorized"})


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_actor_whose_leads_edit_is_denied_is_refused(h2, seat):
    s = h2
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    with pytest.raises(AccessDenied):
        seats.authorize(s["user"].pk, effective(s["user"]), role=seat, context=seats.HANDOFF)


def test_the_database_recheck_honours_a_revocation_made_after_the_request_was_authorized(h2):
    s = h2
    stale = effective(s["user"])  # resolved when the request arrived
    seats.authorize(s["user"].pk, stale, role=DISPO, context=seats.HANDOFF)
    MembershipPermission.objects.create(membership=s["user"], permission=s["catalog"]["leads.edit"], effect="deny")
    with pytest.raises(AccessDenied):
        seats.reauthorize(s["c1"].pk, s["user"].pk, role=DISPO, context=seats.HANDOFF)


def test_the_recheck_refuses_a_removed_or_disabled_actor_and_another_company_s_member(h2):
    s = h2
    actor = s["member"](s["c1"], "actor@example.com", "user")
    seats.reauthorize(s["c1"].pk, actor.pk, role=TC, context=seats.HANDOFF)
    get_user_model().objects.filter(pk=actor.user_id).update(is_active=False)
    with pytest.raises(AccessDenied):
        seats.reauthorize(s["c1"].pk, actor.pk, role=TC, context=seats.HANDOFF)
    gone = s["member"](s["c1"], "gone-actor@example.com", "user")
    CompanyMembership.objects.filter(pk=gone.pk).update(status="removed")
    with pytest.raises(AccessDenied):
        seats.reauthorize(s["c1"].pk, gone.pk, role=TC, context=seats.HANDOFF)
    with pytest.raises(AccessDenied):
        seats.reauthorize(s["c1"].pk, s["other"].pk, role=TC, context=seats.HANDOFF)  # c2's member
    with pytest.raises(AccessDenied):
        seats.reauthorize(s["c1"].pk, None, role=TC, context=seats.HANDOFF)  # system actor


@pytest.mark.parametrize("seat", OTHER_SEATS + ["va", "owner"])
def test_no_other_seat_is_fillable_through_the_handoff(h2, seat):
    s = h2
    for who in ("user", "admin"):
        with pytest.raises(AccessValidationError) as caught:
            seats.authorize(s[who].pk, effective(s[who]), role=seat, context=seats.HANDOFF)
        assert caught.value.code == "invalid_seat_role"
        with pytest.raises(AccessValidationError):
            seats.reauthorize(s["c1"].pk, s[who].pk, role=seat, context=seats.HANDOFF)
    with pytest.raises(AccessValidationError) as caught:
        seats.handoff_holder(s["c1"].pk, seat, s["both"].pk)
    assert caught.value.code == "invalid_seat_role"
    with pytest.raises(AccessValidationError):
        seats.handoff_holders(s["c1"].pk, {DISPO: s["dispo"].pk, seat: s["both"].pk})


def test_the_handoff_permission_does_not_leak_into_the_ordinary_contexts(h2):
    s = h2
    for seat in [DISPO, TC, *OTHER_SEATS]:
        for context in (seats.ASSIGN, seats.CLEAR):
            with pytest.raises(AccessDenied):
                seats.authorize(s["user"].pk, effective(s["user"]), role=seat, context=context)
            with pytest.raises(AccessDenied):
                seats.reauthorize(s["c1"].pk, s["user"].pk, role=seat, context=context)
            seats.authorize(s["admin"].pk, effective(s["admin"]), role=seat, context=context)  # unchanged
    assert seats.HANDOFF_JOB_ROLES == {"operations": "operations", "tc": "tc"}


# --- holder eligibility ----------------------------------------------------------------------


def test_an_operations_member_is_eligible_for_dispo_and_a_tc_member_for_tc(h2):
    s = h2
    assert seats.handoff_holder(s["c1"].pk, DISPO, s["dispo"].pk) == s["dispo"]
    assert seats.handoff_holder(s["c1"].pk, TC, s["coord"].pk) == s["coord"]
    assert seats.handoff_holder(s["c1"].pk, DISPO, s["both"].pk) == s["both"]
    assert seats.handoff_holder(s["c1"].pk, TC, s["both"].pk) == s["both"]
    assert seats.handoff_holder(s["c1"].pk, DISPO, s["admin_dispo"].pk) == s["admin_dispo"]  # an Admin may hold


def test_dispo_and_tc_eligibility_are_distinct(h2):
    s = h2
    exc = holder_code(h2, TC, s["dispo"])  # Operations only
    assert (exc.code, exc.role, exc.required_job_role) == ("seat_holder_ineligible", "tc", "tc")
    assert api_answer(exc) == (400, {"detail": "The TC seat needs a member with the TC job role.",
                                     "code": "seat_holder_ineligible"})
    exc = holder_code(h2, DISPO, s["coord"])  # TC only
    assert (exc.code, exc.role, exc.required_job_role) == ("seat_holder_ineligible", "operations", "operations")
    assert api_answer(exc)[1]["detail"] == "The Dispo seat needs a member with the Operations job role."


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_a_member_with_neither_role_is_ineligible(h2, seat):
    s = h2
    assert holder_code(s, seat, s["neither"]).code == "seat_holder_ineligible"
    assert holder_code(s, seat, s["admin"]).code == "seat_holder_ineligible"  # Admin access is not a job role


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_an_inactive_job_role_does_not_count(h2, seat):
    s = h2
    JobRole.objects.filter(company=s["c1"], slug=seats.HANDOFF_JOB_ROLES[seat]).update(is_active=False)
    assert holder_code(s, seat, s["both"]).code == "seat_holder_ineligible"


def test_a_job_role_with_the_same_slug_in_another_company_does_not_count(h2):
    s = h2
    member = give(s["member"](s["c1"], "sales-only@example.com", "user"), "sales")
    assert role(s["c2"], "operations").is_active  # c2 has the role; the member is c1's
    assert holder_code(s, DISPO, member).code == "seat_holder_ineligible"


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_a_job_role_held_in_another_company_by_the_same_person_does_not_count(h2, seat):
    s = h2
    here = s["member"](s["c1"], "two-hats@example.com", "user")
    there = CompanyMembership.objects.create(company=s["c2"], user=here.user, access_level="user", status="active",
                                             joined_at=timezone.now())
    give(there, "operations", "tc")  # eligible in c2 only
    assert seats.handoff_holder(s["c2"].pk, seat, there.pk) == there
    assert holder_code(s, seat, here).code == "seat_holder_ineligible"


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_inactive_membership_and_inactive_account_are_not_found(h2, seat):
    s = h2
    removed = give(s["member"](s["c1"], "removed@example.com", "user"), "operations", "tc")
    CompanyMembership.objects.filter(pk=removed.pk).update(status="removed")
    disabled = give(s["member"](s["c1"], "disabled@example.com", "user"), "operations", "tc")
    get_user_model().objects.filter(pk=disabled.user_id).update(is_active=False)
    pending = s["member"](s["c1"], "pending@example.com", "user", status="pending")
    for member in (removed, disabled, pending, "00000000-0000-0000-0000-000000000000"):
        exc = holder_code(s, seat, member)
        assert exc.code == "seat_holder_not_found", member
        assert api_answer(exc) == (400, {"detail": "No such member to assign.", "code": "seat_holder_not_found"})


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_a_read_only_member_is_refused_even_with_the_job_role(h2, seat):
    exc = holder_code(h2, seat, h2["ro_dispo"])
    assert exc.code == "seat_holder_read_only"
    assert api_answer(exc)[0] == 400


@pytest.mark.parametrize("seat", [DISPO, TC])
def test_another_company_s_member_is_not_found_and_answered_alike(h2, seat):
    s = h2
    assert holder_code(s, seat, s["foreign_dispo"]).code == "seat_holder_not_found"
    assert seats.handoff_holder(s["c2"].pk, seat, s["foreign_dispo"].pk) == s["foreign_dispo"]  # its own company


# --- several seats at once (the shape H3 reports) ------------------------------------------


def test_handoff_holders_returns_every_valid_holder(h2):
    s = h2
    holders, problems = seats.handoff_holders(s["c1"].pk, {DISPO: s["dispo"].pk, TC: s["coord"].pk})
    assert holders == {DISPO: s["dispo"], TC: s["coord"]} and problems == {}


def test_handoff_holders_reports_every_problem_by_seat(h2):
    s = h2
    holders, problems = seats.handoff_holders(s["c1"].pk, {DISPO: s["coord"].pk, TC: s["ro_dispo"].pk})
    assert holders == {} and problems == {DISPO: "seat_holder_ineligible", TC: "seat_holder_read_only"}
    holders, problems = seats.handoff_holders(s["c1"].pk, {DISPO: s["dispo"].pk, TC: s["foreign_dispo"].pk})
    assert holders == {DISPO: s["dispo"]} and problems == {TC: "seat_holder_not_found"}


def test_handoff_holders_skips_unrequested_seats(h2):
    s = h2
    assert seats.handoff_holders(s["c1"].pk, {DISPO: None, TC: s["coord"].pk}) == ({TC: s["coord"]}, {})
    assert seats.handoff_holders(s["c1"].pk, {}) == ({}, {})


def test_the_problems_fit_the_move_form_error_shape(h2):
    from apps.leads.move_gates import MoveFormInvalid

    s = h2
    _, problems = seats.handoff_holders(s["c1"].pk, {DISPO: s["coord"].pk, TC: s["dispo"].pk})
    status, body = api_answer(MoveFormInvalid(problems))
    assert status == 400 and body["code"] == "move_form_invalid"
    assert body["fields"] == {DISPO: [{"code": "seat_holder_ineligible"}], TC: [{"code": "seat_holder_ineligible"}]}


def test_the_handoff_path_writes_nothing(h2):
    s = h2
    before = LeadEvent.objects.count()
    authorize(s, s["user"], DISPO)
    authorize(s, s["user"], TC)
    seats.handoff_holders(s["c1"].pk, {DISPO: s["dispo"].pk, TC: s["coord"].pk}, lock=True)
    seats.handoff_holders(s["c1"].pk, {DISPO: s["coord"].pk, TC: s["dispo"].pk})
    nothing_written(s, before)


def test_handoff_holders_query_count_is_bounded(h2, django_assert_max_num_queries):
    s = h2
    with django_assert_max_num_queries(4):  # per seat: the holder, then its job role
        seats.handoff_holders(s["c1"].pk, {DISPO: s["dispo"].pk, TC: s["coord"].pk})


# --- ordinary seat endpoints stay Admin-only -------------------------------------------------


def seat_url(s, lead_id, seat):
    return reverse("lead-seat", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id, "role": seat})


@pytest.mark.parametrize("seat", [DISPO, TC, *OTHER_SEATS])
def test_a_user_with_leads_edit_still_cannot_assign_through_the_ordinary_endpoint(h2, seat):
    s = h2
    assert effective(s["user"]).allows("leads.edit")
    holder = s["both"] if seat in (DISPO, TC) else s["user2"]
    before = LeadEvent.objects.count()
    res = api(s, "user").put(seat_url(s, s["lead"]["id"], seat),
                             {"expected_version": 1, "membership": str(holder.pk)}, format="json")
    assert res.status_code == 403 and res.json()["code"] == "not_authorized", res.json()
    assert res.json()["detail"] == "Only an Admin can change a lead's seats."
    nothing_written(s, before)


@pytest.mark.parametrize("seat", ["sales", DISPO, TC])
def test_a_user_with_leads_edit_still_cannot_clear_through_the_ordinary_endpoint(h2, seat):
    s = h2
    if seat != "sales":
        assert api(s, "admin").put(seat_url(s, s["lead"]["id"], seat),
                                   {"expected_version": 1, "membership": str(s["both"].pk)}, format="json").status_code == 200
    version = Lead.objects.get(pk=s["lead"]["id"]).version
    seats_before = dict(LeadSeat.objects.filter(lead_id=s["lead"]["id"]).values_list("role", "membership_id"))
    res = api(s, "user").delete(f"{seat_url(s, s['lead']['id'], seat)}?expected_version={version}")
    assert res.status_code == 403 and res.json()["code"] == "not_authorized", res.json()
    assert dict(LeadSeat.objects.filter(lead_id=s["lead"]["id"]).values_list("role", "membership_id")) == seats_before


def test_admin_ordinary_assignment_and_clearing_are_unchanged(h2):
    s = h2
    lead_id = s["lead"]["id"]
    # Ordinary assignment keeps its own holder rule: no job-role requirement (the hand-off rule is separate).
    res = api(s, "admin").put(seat_url(s, lead_id, DISPO), {"expected_version": 1, "membership": str(s["neither"].pk)},
                              format="json")
    assert res.status_code == 200 and res.json()["version"] == 2
    res = api(s, "admin").delete(f"{seat_url(s, lead_id, DISPO)}?expected_version=2")
    assert res.status_code == 200 and res.json()["version"] == 3
    res = api(s, "admin").put(seat_url(s, lead_id, TC), {"expected_version": 3, "membership": str(s["ro_dispo"].pk)},
                              format="json")
    assert res.status_code == 400 and res.json()["code"] == "seat_holder_read_only"
