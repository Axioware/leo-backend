"""Helpers for posting the membership admin forms like a browser does."""

from django.urls import reverse


def change_url(m):
    return reverse("admin:accounts_companymembership_change", args=[m.pk])


def add_url():
    return reverse("admin:accounts_companymembership_add")


def post_change(client, m, *, status=None, access_level=None, new_roles=(), extra=None):
    """Post the change form. Unspecified fields are posted unchanged."""
    p = "job_role_assignments"
    data = {
        "status": status or m.status,
        "access_level": access_level or m.access_level,
        f"{p}-TOTAL_FORMS": len(new_roles),
        f"{p}-INITIAL_FORMS": 0,
        f"{p}-MIN_NUM_FORMS": 0,
        f"{p}-MAX_NUM_FORMS": 1000,
    }
    for j, role in enumerate(new_roles):
        data[f"{p}-{j}-membership"] = str(m.pk)
        data[f"{p}-{j}-job_role"] = str(role.pk)
    data.update(extra or {})
    return client.post(change_url(m), data)


def form_errors(response):
    """All error strings of the rendered admin form (empty if none)."""
    form = response.context["adminform"].form
    return [str(e) for errs in form.errors.values() for e in errs]
