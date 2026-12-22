import uuid

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.access.tests.drf_support import client_for, jwt_client
from apps.accounts.models import Company
from apps.teams.models import Team

from .helpers import members_of, team_of

pytestmark = pytest.mark.django_db


def url(name, company, **kwargs):
    return reverse(name, kwargs={"company_id": company.pk, **kwargs})


def as_(people, who):
    return client_for(people[who].user)


def endpoints(company, team_id, membership_id):
    """(method, url, body) for all eight endpoints."""
    t = {"team_id": team_id}
    return [
        ("get", url("team-list", company), None),
        ("post", url("team-list", company), {"name": "N", "member_ids": [str(membership_id)]}),
        ("get", url("team-detail", company, **t), None),
        ("patch", url("team-detail", company, **t), {"name": "N"}),
        ("delete", url("team-detail", company, **t), None),
        ("get", url("team-members", company, **t), None),
        ("post", url("team-members", company, **t), {"membership_id": str(membership_id)}),
        ("delete", url("team-member", company, membership_id=membership_id, **t), None),
        ("get", url("team-unassigned-members", company), None),
    ]


def statuses(client, calls):
    return [getattr(client, method)(path, body, format="json").status_code for method, path, body in calls]


def test_the_whole_life_of_a_team(people):
    client, c1 = jwt_client(people["grantee"].user), people["c1"]
    r = client.post(
        url("team-list", c1),
        {"name": "Pod A", "member_ids": [str(people["user"].pk)]}, format="json",
    )
    assert r.status_code == 201, r.content
    team_id = r.json()["id"]
    assert r.json()["name"] == "Pod A"
    assert [m["id"] for m in r.json()["members"]] == [str(people["user"].pk)]

    members = url("team-members", c1, team_id=team_id)
    r = client.post(members, {"membership_id": str(people["ro"].pk)}, format="json")
    assert r.status_code == 201 and len(r.json()["members"]) == 2
    assert client.get(members).json()["count"] == 2

    r = client.patch(url("team-detail", c1, team_id=team_id), {"name": "Pod B"}, format="json")
    assert r.status_code == 200 and r.json()["name"] == "Pod B"
    assert client.get(url("team-list", c1)).json()["count"] == 1
    assert client.get(url("team-detail", c1, team_id=team_id)).status_code == 200

    one = url("team-member", c1, team_id=team_id, membership_id=people["ro"].pk)
    assert client.delete(one).status_code == 204
    assert client.delete(url("team-detail", c1, team_id=team_id)).status_code == 204
    assert not Team.objects.exists()
    unassigned = client.get(url("team-unassigned-members", c1)).json()
    assert str(people["user"].pk) in {m["id"] for m in unassigned["results"]}


def test_errors_have_a_status_and_a_code(people):
    client, c1 = as_(people, "admin"), people["c1"]
    team = team_of(people, "user")
    members = url("team-members", c1, team_id=team.pk)

    def outcome(response):
        return response.status_code, response.json()["code"]

    assert outcome(client.post(members, {"membership_id": str(people["user"].pk)})) == (409, "already_member")
    last = url("team-member", c1, team_id=team.pk, membership_id=people["user"].pk)
    assert outcome(client.delete(last)) == (409, "last_member")
    missing = url("team-member", c1, team_id=team.pk, membership_id=people["ro"].pk)
    assert outcome(client.delete(missing)) == (404, "not_a_member")
    assert outcome(client.post(members, {"membership_id": str(people["pending"].pk)})) == (400, "member_not_active")
    assert members_of(team) == {people["user"].pk}


@pytest.mark.parametrize(
    "body",
    [
        {}, {"name": "P"}, {"name": "P", "member_ids": []}, {"name": "", "member_ids": ["x"]},
        {"name": "P", "member_ids": ["not-a-uuid"]},
    ],
)
def test_invalid_create_bodies(people, body):
    r = as_(people, "admin").post(url("team-list", people["c1"]), body, format="json")
    assert r.status_code == 400 and not Team.objects.exists()


@pytest.mark.parametrize("who", ["user", "ro", "manager"])
def test_every_endpoint_needs_the_teams_permission(people, who):
    team = team_of(people, "user", "ro")
    calls = endpoints(people["c1"], team.pk, people["ro"].pk)
    assert statuses(as_(people, who), calls) == [403] * len(calls)
    assert Team.objects.get().name == "Pod A" and len(members_of(team)) == 2


def test_anonymous_and_outsiders(people):
    team = team_of(people, "user", "ro")
    calls = endpoints(people["c1"], team.pk, people["ro"].pk)
    assert statuses(APIClient(), calls) == [401] * len(calls)
    assert statuses(as_(people, "other"), calls) == [404] * len(calls)
    for who in ("pending", "removed"):
        assert statuses(as_(people, who), calls) == [404] * len(calls)


def test_a_suspended_company(people):
    Company.objects.filter(pk=people["c1"].pk).update(status="suspended")
    assert as_(people, "admin").get(url("team-list", people["c1"])).status_code == 403


def test_a_foreign_team_looks_exactly_like_a_missing_one(people):
    foreign = team_of(people, "other", company="c2")
    client, c1 = as_(people, "admin"), people["c1"]

    def answers(team_id):
        calls = [c for c in endpoints(c1, team_id, people["user"].pk) if str(team_id) in c[1]]
        return [
            (r.status_code, r.json())
            for r in (getattr(client, m)(p, b, format="json") for m, p, b in calls)
        ]

    real = answers(foreign.pk)
    assert real == answers(uuid.uuid4()) and {status for status, _ in real} == {404}
    assert members_of(foreign) == {people["other"].pk} and Team.objects.get(pk=foreign.pk).name == "Pod A"
    listed = client.get(url("team-list", c1)).json()
    assert listed["count"] == 0


def test_foreign_membership_ids_do_not_leak(people):
    client, c1 = as_(people, "admin"), people["c1"]
    team = team_of(people, "user", "ro")
    members = url("team-members", c1, team_id=team.pk)

    def answer(membership_id):
        add = client.post(members, {"membership_id": str(membership_id)}, format="json")
        remove = client.delete(url("team-member", c1, team_id=team.pk, membership_id=membership_id))
        create = client.post(
            url("team-list", c1), {"name": "P", "member_ids": [str(membership_id)]}, format="json"
        )
        return [(r.status_code, r.json()) for r in (add, remove, create)]

    assert answer(people["other"].pk) == answer(uuid.uuid4())
    assert len(members_of(team)) == 2 and Team.objects.count() == 1


def test_a_company_in_the_body_is_ignored(people):
    r = as_(people, "admin").post(
        url("team-list", people["c1"]),
        {"name": "P", "member_ids": [str(people["user"].pk)],
         "company": str(people["c2"].pk), "company_id": str(people["c2"].pk)},
        format="json",
    )
    assert r.status_code == 201 and Team.objects.get().company_id == people["c1"].pk


def test_put_is_not_offered(people):
    team = team_of(people, "user")
    r = as_(people, "admin").put(url("team-detail", people["c1"], team_id=team.pk), {"name": "X"})
    assert r.status_code == 405


def test_listing_does_not_query_per_team(people, django_assert_max_num_queries):
    for index in range(5):
        team_of(people, "user", "ro", name=f"T{index}")
    client = as_(people, "admin")
    with django_assert_max_num_queries(7):
        assert client.get(url("team-list", people["c1"])).json()["count"] == 5


# --- switched-off accounts (Stage 11.0, F3) -------------------------------------------------------


def test_switched_off_accounts_over_the_api(people):
    from apps.accounts.models import User

    client, c1 = as_(people, "admin"), people["c1"]
    team = team_of(people, "ro")
    User.objects.filter(pk=people["user"].user_id).update(is_active=False)

    unassigned = client.get(url("team-unassigned-members", c1)).json()
    ids = {m["id"] for m in unassigned["results"]}
    assert str(people["user"].pk) not in ids and str(people["admin2"].pk) in ids
    assert unassigned["count"] == len(ids)

    r = client.post(url("team-list", c1), {"name": "Pod B", "member_ids": [str(people["user"].pk)]}, format="json")
    assert (r.status_code, r.json()["code"]) == (400, "member_not_active")
    assert Team.objects.count() == 1

    r = client.post(url("team-members", c1, team_id=team.pk), {"membership_id": str(people["user"].pk)}, format="json")
    assert (r.status_code, r.json()["code"]) == (400, "member_not_active")
    assert members_of(team) == {people["ro"].pk}
