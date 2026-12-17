"""
Building blocks for the Django-admin membership screens.

The admin never writes ``access_level``/``status`` itself: it plans the changes
(``plan_steps``) and runs them through the Stage 3 services (``apply_steps``).
Every access rule therefore lives in ``apps.access.services`` only.

``AdminSaveRejected`` is deliberately NOT a ``ValidationError``/``Exception``
subclass that Django handles: it must travel out of the admin's own
``transaction.atomic()`` (so everything the POST did is rolled back) and be
caught by ``CompanyMembershipAdmin.changeform_view`` afterwards.
"""

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.accounts.models import CompanyMembership

from .actors import Actor
from .exceptions import AccessDenied, AccessValidationError
from .services import change_access_level, set_membership_status

Status = CompanyMembership.Status

LEVEL = "access_level"
STATUS = "status"


class AdminSaveRejected(Exception):
    """A submission could not be applied; everything it did must be rolled back."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class AdminSaveConflict(AdminSaveRejected):
    """PostgreSQL rolled the submission back to break a deadlock (40P01)."""

    def __init__(self):
        super().__init__(
            "deadlock",
            "Another operation conflicted with this change. Nothing was saved. "
            "Please try again.",
        )


def rejection_from(exc):
    """Translate a service/validation error into an ``AdminSaveRejected``."""
    code = getattr(exc, "code", None) or "rejected"
    if isinstance(exc, ValidationError) and hasattr(exc, "messages"):
        message = " ".join(exc.messages)
    else:
        message = getattr(exc, "message", None) or str(exc)
    return AdminSaveRejected(code, message)


def plan_steps(current_level, current_status, new_level, new_status):
    """
    The ordered service calls needed to get from the current to the desired
    state. ``None`` means "this field is not being edited".

    Removed -> active goes status first: the service refuses level changes on a
    removed membership. Everything else goes level first, so a pending
    membership can be promoted (e.g. the zero-Admin repair) and then activated.
    """
    steps = []
    if new_level is not None and new_level != current_level:
        steps.append((LEVEL, new_level))
    if new_status is not None and new_status != current_status:
        steps.append((STATUS, new_status))
    if (
        current_status == Status.REMOVED
        and new_status == Status.ACTIVE
        and steps
        and steps[0][0] == LEVEL
    ):
        steps.reverse()
    return steps


def apply_steps(user, membership_id, steps):
    """Run the steps through the services as a Django-admin operator, in order."""
    actor = Actor.django_admin(user)
    results = []
    for field, value in steps:
        if field == LEVEL:
            results.append(change_access_level(actor, membership_id, value))
        else:
            results.append(set_membership_status(actor, membership_id, value))
    return results


def dry_run(user, membership_id, steps):
    """
    Run the real services and roll everything back, so the form can show the
    services' own verdict without duplicating a single rule. Errors propagate.
    """
    with transaction.atomic():
        apply_steps(user, membership_id, steps)
        transaction.set_rollback(True)


class MembershipAddForm(forms.ModelForm):
    """New memberships carry only who and where; they always start pending/user."""

    class Meta:
        model = CompanyMembership
        fields = ("company", "user")


class MembershipChangeForm(forms.ModelForm):
    """
    ``access_level`` and ``status`` are edited here, but the form never saves
    them: ``CompanyMembershipAdmin.save_model`` applies them via the services.

    ``_operator`` and ``_rejection`` are bound per request by the admin's
    ``get_form``.
    """

    _operator = None
    _rejection = None

    class Meta:
        model = CompanyMembership
        fields = ("access_level", "status")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original = (self.instance.access_level, self.instance.status)

    def _post_clean(self):
        super()._post_clean()
        if self._errors:
            # Django has copied the submitted values onto the instance. An
            # invalid form is re-rendered, and the inline (read-only for
            # removed memberships) must see the real state, not a submission
            # that is being refused. In-memory only; nothing is saved here.
            self.instance.refresh_from_db(fields=["access_level", "status"])

    def clean(self):
        cleaned = super().clean()
        if self._rejection is not None:
            # Second rendering pass after a failed save: show the failure.
            if isinstance(self._rejection, AdminSaveConflict):
                raise ValidationError(self._rejection.message, code=self._rejection.code)
            raise ValidationError(
                "The change was not applied and nothing was saved: "
                f"{self._rejection.message} ({self._rejection.code})",
                code=self._rejection.code,
            )
        if self.errors or self._operator is None or not self.instance.pk:
            return cleaned
        steps = plan_steps(
            *self._original,
            cleaned.get(LEVEL),
            cleaned.get(STATUS),
        )
        if steps:
            try:
                dry_run(self._operator, self.instance.pk, steps)
            except (AccessDenied, AccessValidationError) as exc:
                rej = rejection_from(exc)
                raise ValidationError(
                    f"{rej.message} ({rej.code})", code=rej.code
                ) from None
        return cleaned


__all__ = [
    "AdminSaveConflict",
    "AdminSaveRejected",
    "MembershipAddForm",
    "MembershipChangeForm",
    "apply_steps",
    "dry_run",
    "plan_steps",
    "rejection_from",
]
