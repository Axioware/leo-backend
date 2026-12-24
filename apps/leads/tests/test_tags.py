"""
Stage L1b-3: the tag catalogue (GET / POST tags/, PATCH tags/{id}/: settings.pipelines) and tags on
a lead (PUT / DELETE leads/{id}/tags/{tag_id}/: leads.edit). Normalisation, case-insensitive
uniqueness, usage counts within the member's scope, the ?tag= filter (ANY), no-ops, versions,
events, archived / deleted leads, tenancy, rollback and query counts.
"""

import pytest
from django.urls import reverse

from apps.access.models import MembershipPermission
from apps.accounts.models import Company
from apps.leads import tags
from apps.leads.models import Lead, LeadEvent, LeadTag, Tag

from .conftest import api, lead_url, leads_url, post_lead

pytestmark = pytest.mark.django_db


def tags_url(s, company="c1"):
    return reverse("tag-list", kwargs={"company_id": s[company].pk})


def tag_url(s, tag_id, company="c1"):
    return reverse("tag-detail", kwargs={"company_id": s[company].pk, "tag_id": tag_id})


def lead_tag_url(s, lead_id, tag_id, company="c1"):
    return reverse("lead-tag", kwargs={"company_id": s[company].pk, "lead_id": lead_id, "tag_id": tag_id})


def create(s, who, name="Probate", company="c1", **extra):
    return api(s, who).post(tags_url(s, company), {"name": name, **extra}, format="json")


def put(s, who, lead_id, tag_id, company="c1"):
    return api(s, who).put(lead_tag_url(s, lead_id, tag_id, company))


def remove(s, who, lead_id, tag_id, company="c1"):
    return api(s, who).delete(lead_tag_url(s, lead_id, tag_id, company))


def version(lead_id):
    return Lead.objects.get(pk=lead_id).version


def tag_events(lead_id):
    return list(LeadEvent.objects.filter(lead_id=lead_id, kind__startswith="tag_").order_by("created_at", "id")
                .values_list("kind", "data"))


@pytest.fixture
def lead(crm):
    s = crm
    s["lead"] = post_lead(s, "admin", first_name="Pat", assign_to=str(s["user"].pk)).json()
    s["tag"] = Tag.objects.create(company=s["c1"], name="Probate", color="#a855f7")
    s["c2_tag"] = Tag.objects.create(company=s["c2"], name="Probate")
    return s


# --- catalogue ------------------------------------------------------------------------------


def test_admin_creates_a_tag_trimmed_with_lowercase_color(crm):
    s = crm
    res = create(s, "admin", "  Follow up  ", color="#3B82F6")
    assert res.status_code == 201 and "no-store" in res["Cache-Control"]
    body = res.json()
    assert body["name"] == "Follow up" and body["color"] == "#3b82f6" and body["usage_count"] == 0
    assert Tag.objects.get(pk=body["id"]).company_id == s["c1"].pk


def test_user_and_read_only_cannot_manage_tags_by_default(lead):
    s = lead
    for who in ("user", "ro"):
        assert create(s, who, "Nope").status_code == 403
        assert api(s, who).patch(tag_url(s, s["tag"].pk), {"name": "X"}, format="json").status_code == 403
    assert not Tag.objects.filter(name="Nope").exists()
    assert Tag.objects.get(pk=s["tag"].pk).name == "Probate"


def test_a_user_granted_settings_pipelines_may_manage_tags(lead):
    s = lead
    MembershipPermission.objects.create(
        membership=s["user"], permission=s["catalog"]["settings.pipelines"], effect="grant",
    )
    assert create(s, "user", "Vacant").status_code == 201
    assert api(s, "user").patch(tag_url(s, s["tag"].pk), {"color": "#000000"}, format="json").status_code == 200


def test_applying_tags_does_not_grant_catalogue_administration(lead):
    s = lead
    # user can tag leads (leads.edit) ...
    assert put(s, "user", s["lead"]["id"], s["tag"].pk).status_code == 200
    # ... but never create or rename tags.
    assert create(s, "user", "Mine").status_code == 403
    assert api(s, "user").patch(tag_url(s, s["tag"].pk), {"name": "Renamed"}, format="json").status_code == 403


@pytest.mark.parametrize("name", ["probate", "PROBATE", "  Probate "])
def test_names_are_unique_ignoring_case(lead, name):
    s = lead
    res = create(s, "admin", name)
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.filter(company=s["c1"]).count() == 1


def test_another_company_may_use_the_same_name(lead):
    s = lead
    assert Tag.objects.filter(name="Probate").count() == 2  # one per company, from the fixture
    assert create(s, "admin", "Absentee").status_code == 201
    assert create(s, "other", "Absentee", company="c2").status_code == 403  # a User there


@pytest.mark.parametrize("body", [
    {"name": ""}, {"name": "   "}, {"name": "x" * 61}, {"name": None}, {"name": 7},
    {"name": "Ok", "color": "blue"}, {"name": "Ok", "color": "#12345"}, {"name": "Ok", "color": "#1234567"},
    {"color": "#ffffff"},
])
def test_catalogue_validation(lead, body):
    s = lead
    res = api(s, "admin").post(tags_url(s), body, format="json")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


def test_sixty_character_names_and_empty_colors_are_accepted(lead):
    s = lead
    res = create(s, "admin", "n" * 60, color="")
    assert res.status_code == 201 and res.json()["color"] == ""


def test_unknown_fields_are_rejected(lead):
    s = lead
    assert create(s, "admin", "Ok", company_id=str(s["c2"].pk)).json()["code"] == "unknown_field"
    res = api(s, "admin").patch(tag_url(s, s["tag"].pk), {}, format="json")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


def test_rename_and_recolor(lead):
    s = lead
    res = api(s, "admin").patch(tag_url(s, s["tag"].pk), {"name": " Probate leads ", "color": "#ABCDEF"}, format="json")
    assert res.status_code == 200
    assert res.json()["name"] == "Probate leads" and res.json()["color"] == "#abcdef"


def test_renaming_only_the_case_of_its_own_name_is_allowed(lead):
    s = lead
    res = api(s, "admin").patch(tag_url(s, s["tag"].pk), {"name": "PROBATE"}, format="json")
    assert res.status_code == 200 and res.json()["name"] == "PROBATE"


def test_renaming_onto_another_tag_is_409(lead):
    s = lead
    Tag.objects.create(company=s["c1"], name="Vacant")
    res = api(s, "admin").patch(tag_url(s, s["tag"].pk), {"name": "vacant"}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.get(pk=s["tag"].pk).name == "Probate"


def test_no_op_rename_does_not_touch_the_row(lead):
    s = lead
    before = Tag.objects.get(pk=s["tag"].pk).updated_at
    res = api(s, "admin").patch(tag_url(s, s["tag"].pk), {"name": "Probate", "color": "#A855F7"}, format="json")
    assert res.status_code == 200
    assert Tag.objects.get(pk=s["tag"].pk).updated_at == before


def test_another_companys_tag_is_404_for_the_catalogue(lead):
    s = lead
    res = api(s, "admin").patch(tag_url(s, s["c2_tag"].pk), {"name": "Mine"}, format="json")
    assert res.status_code == 404 and res.json()["code"] == "tag_not_found"


def test_the_list_is_the_companys_tags_by_name_for_any_member(lead):
    s = lead
    Tag.objects.create(company=s["c1"], name="absentee")
    Tag.objects.create(company=s["c1"], name="Vacant")
    for who in ("admin", "user", "ro"):
        res = api(s, who).get(tags_url(s))
        assert res.status_code == 200
        assert [t["name"] for t in res.json()] == ["absentee", "Probate", "Vacant"]
    assert [t["id"] for t in api(s, "other").get(tags_url(s, "c2")).json()] == [str(s["c2_tag"].pk)]
    assert api(s, "other").get(tags_url(s)).status_code == 404  # not a member of c1


def test_usage_count_is_within_the_members_scope_and_skips_deleted_leads(lead):
    s = lead
    seen = s["lead"]["id"]
    hidden = post_lead(s, "admin", first_name="Hidden").json()["id"]
    archived = post_lead(s, "admin", first_name="Arch", assign_to=str(s["user"].pk)).json()["id"]
    deleted = post_lead(s, "admin", first_name="Gone").json()["id"]
    for lead_id in (seen, hidden, archived, deleted):
        assert put(s, "admin", lead_id, s["tag"].pk).status_code == 200
    archive = reverse("lead-archive", kwargs={"company_id": s["c1"].pk, "lead_id": archived})
    api(s, "admin").post(archive, {"expected_version": 2}, format="json")
    api(s, "admin").delete(f"{lead_url(s, deleted)}?expected_version=2")

    def count(who):
        return {t["name"]: t["usage_count"] for t in api(s, who).get(tags_url(s)).json()}["Probate"]

    assert count("admin") == 3  # seen, hidden, archived; not the deleted one
    assert count("user") == 2   # own scope: seen and archived (Sales seat); not hidden
    assert count("user2") == 0


def test_tag_list_query_count_is_flat(lead, django_assert_max_num_queries):
    s = lead
    for i in range(20):
        Tag.objects.create(company=s["c1"], name=f"t{i}")
    with django_assert_max_num_queries(8):
        res = api(s, "user").get(tags_url(s))
    assert res.status_code == 200 and len(res.json()) == 21


# --- tags on a lead -------------------------------------------------------------------------


def test_user_puts_and_removes_a_tag_with_version_and_events(lead):
    s = lead
    lead_id = s["lead"]["id"]
    res = put(s, "user", lead_id, s["tag"].pk)
    assert res.status_code == 200 and "no-store" in res["Cache-Control"]
    body = res.json()
    assert body["version"] == 2
    assert body["tags"] == [{"id": str(s["tag"].pk), "name": "Probate", "color": "#a855f7"}]
    res = remove(s, "user", lead_id, s["tag"].pk)
    assert res.status_code == 200 and res.json()["version"] == 3 and res.json()["tags"] == []
    assert tag_events(lead_id) == [("tag_added", {"tag": str(s["tag"].pk)}), ("tag_removed", {"tag": str(s["tag"].pk)})]
    assert LeadEvent.objects.filter(lead_id=lead_id, kind="tag_added").get().actor_id == s["user"].pk


def test_same_state_operations_are_no_ops(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert remove(s, "user", lead_id, s["tag"].pk).json()["version"] == 1
    put(s, "user", lead_id, s["tag"].pk)
    assert put(s, "user", lead_id, s["tag"].pk).json()["version"] == 2
    assert LeadTag.objects.filter(lead_id=lead_id).count() == 1
    assert [k for k, _ in tag_events(lead_id)] == ["tag_added"]


def test_tag_changes_make_a_stale_expected_version_conflict(lead):
    s = lead
    lead_id = s["lead"]["id"]
    put(s, "user", lead_id, s["tag"].pk)
    res = api(s, "admin").patch(lead_url(s, lead_id), {"expected_version": 1, "temperature": "hot"}, format="json")
    assert res.status_code == 409 and res.json()["current_version"] == 2


def test_read_only_cannot_tag(lead):
    s = lead
    assert put(s, "ro", s["lead"]["id"], s["tag"].pk).status_code == 403
    put(s, "admin", s["lead"]["id"], s["tag"].pk)
    assert remove(s, "ro", s["lead"]["id"], s["tag"].pk).status_code == 403
    assert LeadTag.objects.count() == 1


def test_out_of_scope_and_cross_company(lead):
    s = lead
    lead_id = s["lead"]["id"]
    assert put(s, "user2", lead_id, s["tag"].pk).json()["code"] == "lead_not_found"
    assert remove(s, "user2", lead_id, s["tag"].pk).json()["code"] == "lead_not_found"
    res = put(s, "admin", lead_id, s["c2_tag"].pk)
    assert res.status_code == 404 and res.json()["code"] == "tag_not_found"
    assert remove(s, "admin", lead_id, s["c2_tag"].pk).json()["code"] == "tag_not_found"
    assert put(s, "other", lead_id, s["c2_tag"].pk, company="c2").json()["code"] == "lead_not_found"
    assert put(s, "admin", lead_id, "00000000-0000-0000-0000-000000000000").json()["code"] == "tag_not_found"
    assert not LeadTag.objects.exists() and version(lead_id) == 1


def test_archived_lead_accepts_tags_and_deleted_lead_is_404(lead):
    s = lead
    lead_id = s["lead"]["id"]
    archive = reverse("lead-archive", kwargs={"company_id": s["c1"].pk, "lead_id": lead_id})
    api(s, "admin").post(archive, {"expected_version": 1}, format="json")
    assert put(s, "user", lead_id, s["tag"].pk).status_code == 200
    api(s, "admin").delete(f"{lead_url(s, lead_id)}?expected_version=3")
    assert remove(s, "admin", lead_id, s["tag"].pk).json()["code"] == "lead_not_found"
    assert LeadTag.objects.filter(lead_id=lead_id).count() == 1


def test_suspended_company_is_403(lead):
    s = lead
    Company.objects.filter(pk=s["c1"].pk).update(status="suspended")
    assert put(s, "admin", s["lead"]["id"], s["tag"].pk).status_code == 403
    assert api(s, "admin").get(tags_url(s)).status_code == 403
    assert create(s, "admin", "X").status_code == 403


@pytest.mark.parametrize("op", ["put", "remove"])
def test_failed_event_write_rolls_back(lead, monkeypatch, op):
    s = lead
    lead_id = s["lead"]["id"]
    if op == "remove":
        put(s, "admin", lead_id, s["tag"].pk)
    links, ver, events = LeadTag.objects.count(), version(lead_id), LeadEvent.objects.count()
    monkeypatch.setattr(tags, "_event", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    client = api(s, "user")
    client.raise_request_exception = False
    url = lead_tag_url(s, lead_id, s["tag"].pk)
    res = client.put(url) if op == "put" else client.delete(url)
    assert res.status_code == 500
    assert (LeadTag.objects.count(), version(lead_id), LeadEvent.objects.count()) == (links, ver, events)


# --- ?tag= filter ---------------------------------------------------------------------------


def test_tag_filter_matches_any_of_the_tags_inside_the_visible_set(lead):
    s = lead
    vacant = Tag.objects.create(company=s["c1"], name="Vacant")
    a = s["lead"]["id"]
    b = post_lead(s, "admin", first_name="B", assign_to=str(s["user"].pk)).json()["id"]
    c = post_lead(s, "admin", first_name="C", assign_to=str(s["user"].pk)).json()["id"]
    hidden = post_lead(s, "admin", first_name="Hidden").json()["id"]
    put(s, "admin", a, s["tag"].pk)
    put(s, "admin", b, vacant.pk)
    put(s, "admin", hidden, s["tag"].pk)

    def ids(who, query):
        return {r["id"] for r in api(s, who).get(f"{leads_url(s)}?{query}").json()["results"]}

    assert ids("admin", f"tag={s['tag'].pk}") == {a, hidden}
    assert ids("admin", f"tag={s['tag'].pk}&tag={vacant.pk}") == {a, b, hidden}
    assert ids("user", f"tag={s['tag'].pk}") == {a}  # never the out-of-scope lead
    assert ids("admin", f"tag={s['c2_tag'].pk}") == set()
    assert c in ids("admin", "tag=")  # an empty value is no filter


def test_tag_filter_validation(lead):
    s = lead
    res = api(s, "admin").get(f"{leads_url(s)}?tag=nope")
    assert res.status_code == 400 and res.json()["code"] == "invalid_filter"
    many = "&".join(f"tag={s['tag'].pk}" for _ in range(21))
    assert api(s, "admin").get(f"{leads_url(s)}?{many}").json()["code"] == "invalid_filter"


# --- L1b-3.1: duplicate names decided by the database's own Lower() index -----------------------


def test_create_reports_409_when_only_the_unique_index_catches_the_duplicate(lead, monkeypatch):
    s = lead
    monkeypatch.setattr(tags, "_name_taken", lambda *a, **k: False)
    res = create(s, "admin", "PROBATE")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.filter(company=s["c1"]).count() == 1


def test_rename_reports_409_when_only_the_unique_index_catches_the_duplicate(lead, monkeypatch):
    s = lead
    vacant = Tag.objects.create(company=s["c1"], name="Vacant")
    monkeypatch.setattr(tags, "_name_taken", lambda *a, **k: False)
    res = api(s, "admin").patch(tag_url(s, vacant.pk), {"name": "probate"}, format="json")
    assert res.status_code == 409 and res.json()["code"] == "tag_name_taken"
    assert Tag.objects.get(pk=vacant.pk).name == "Vacant"


def test_an_unrelated_integrity_error_is_not_reported_as_a_duplicate_name(lead, monkeypatch):
    from django.db import IntegrityError

    from apps.access.actors import Actor
    from apps.access.resolver import get_effective

    s = lead

    def broken_save(self, *args, **kwargs):
        raise IntegrityError("CHECK constraint failed: leads_tag_name_trimmed")

    monkeypatch.setattr(Tag, "save", broken_save)
    with pytest.raises(IntegrityError) as caught:
        tags.create_tag(Actor.api(s["admin"]), s["c1"].pk, get_effective(s["admin"]), "Fresh")
    assert not isinstance(caught.value, tags.TagNameTaken)


def test_only_the_name_constraint_is_recognised():
    from django.db import IntegrityError

    def pg_error(constraint):
        error = IntegrityError("duplicate key")
        cause = type("Cause", (Exception,), {})()
        cause.diag = type("Diag", (), {"constraint_name": constraint})()
        error.__cause__ = cause
        return error

    assert tags._violates_name_unique(pg_error("leads_tag_company_name_unique"))
    assert not tags._violates_name_unique(pg_error("leads_tag_company_id_unique"))
    assert not tags._violates_name_unique(pg_error("leads_tag_name_trimmed"))
    assert tags._violates_name_unique(IntegrityError("UNIQUE constraint failed: index 'leads_tag_company_name_unique'"))
    assert not tags._violates_name_unique(IntegrityError("UNIQUE constraint failed: leads_tag.id"))


def test_name_taken_uses_the_index_expression_and_excludes_the_renamed_tag(lead):
    s = lead
    assert tags._name_taken(s["c1"].pk, "PROBATE")
    assert not tags._name_taken(s["c1"].pk, "PROBATE", exclude_pk=s["tag"].pk)
    assert not tags._name_taken(s["c1"].pk, "Vacant")
    assert tags._name_taken(s["c2"].pk, "probate")  # c2's own Probate
    Tag.objects.filter(company=s["c2"]).delete()
    assert not tags._name_taken(s["c2"].pk, "probate")  # never another company's
