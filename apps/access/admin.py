"""
Django Admin for company access.

CompanyMembershipAdmin changes ``access_level`` and ``status`` ONLY through the
Stage 3 services (see ``admin_forms``). Transaction handling, in the order
Django runs a change-form POST:

  changeform_view  -> ``with transaction.atomic()`` around everything below
    form.is_valid()   our clean() dry-runs the services and rolls the dry run back
    save_model        runs the real services (level/status), no direct writes
    save_related      runs the inline job-role services
    log_change        Django's LogEntry
    response_change   success message + redirect

Any failure in save_model/save_related raises ``AdminSaveRejected``. It is not
caught there, so it leaves Django's atomic block: ALL of the submission (both
membership changes, their AccessChangeLog rows, inline changes) is rolled back
and log_change/response_change never run. Our ``changeform_view`` wrapper then
re-runs the view once with the rejection attached to the form, which makes the
form invalid and re-renders it with a normal error (HTTP 200, nothing written).

A deadlock (SQLSTATE 40P01) on a change-form POST is shown the same way, whether
it was raised by the dry run, by a save or by COMMIT. It is caught only here,
after Django's atomic block has exited, and it is NOT retried: the second pass
cannot save. The services do not retry either, because they are inside that
block. A success message queued before a failed COMMIT is discarded. Every other
database error propagates unchanged, as does a deadlock on the add page or when
something outside this view owns the transaction.
"""

import logging

from django.contrib import admin
from django.contrib.messages.storage import default_storage
from django.core.exceptions import (
    ImproperlyConfigured,
    ValidationError,
)
from django.db import OperationalError, router, transaction

from apps.accounts.admin import MembershipJobRoleInline
from apps.accounts.models import CompanyMembership, MembershipJobRoleChangeLog
from apps.common.retry import is_deadlock

from .actors import OPERATOR_PERMISSION, Actor
from .admin_forms import (
    AdminSaveConflict,
    AdminSaveRejected,
    MembershipAddForm,
    MembershipChangeForm,
    apply_steps,
    plan_steps,
    rejection_from,
)
from .exceptions import AccessDenied, AccessValidationError
from .models import AccessChangeLog, MembershipPermission, Permission
from .services import record_membership_created

logger = logging.getLogger("apps.access.admin")

Status = CompanyMembership.Status

ACCESS_FIELDS = ("access_level", "status")


def is_operator(user):
    """UI hint only. The services re-check operator authority from the DB."""
    return bool(user.is_active and user.is_staff and user.has_perm(OPERATOR_PERMISSION))


@admin.register(CompanyMembership)
class CompanyMembershipAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "company",
        "status",
        "access_level",
        "job_role_names",
        "joined_at",
        "created_at",
    )
    list_filter = ("status", "access_level", "company")
    search_fields = ("user__email", "company__name", "company__slug")
    autocomplete_fields = ("user", "company")
    inlines = [MembershipJobRoleInline]

    # No bypass: no bulk actions, no inline list editing, no "save as new",
    # no delete (set status to "removed" instead).
    actions = None
    list_editable = ()
    save_as = False

    def has_delete_permission(self, request, obj=None):
        return False

    # --- form / fields --------------------------------------------------

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("job_roles")

    @admin.display(description="Job roles")
    def job_role_names(self, obj):
        return ", ".join(role.name for role in obj.job_roles.all()) or "-"

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("company", "user")  # new memberships start pending/user
        return (
            "id", "company", "user", "status", "access_level",
            "joined_at", "created_at", "updated_at",
        )

    def get_inlines(self, request, obj):
        # Job roles are assigned after the membership exists (its company must
        # be known), so the add page has no inline.
        return [] if obj is None else super().get_inlines(request, obj)

    def get_readonly_fields(self, request, obj=None):
        fields = ["id", "created_at", "updated_at"]
        if obj is not None:
            fields += ["company", "user", "joined_at"]
            if not is_operator(request.user):
                fields += list(ACCESS_FIELDS)
        return tuple(fields)

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is None:
            return super().get_form(request, obj, change=change, form=MembershipAddForm, **kwargs)
        form = super().get_form(request, obj, change=change, form=MembershipChangeForm, **kwargs)
        # Bind the operator and (on the second pass) the rejection to this request.
        return type(
            form.__name__,
            (form,),
            {
                "_operator": request.user,
                "_rejection": getattr(request, "_save_rejection", None),
            },
        )

    # --- transaction handling -------------------------------------------

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # Django's atomic block is inside super(). Whatever is caught here has
        # already left it: everything the POST did is rolled back, and no
        # LogEntry exists.
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except AdminSaveRejected as rejection:
            failure = rejection
        except OperationalError as exc:
            if not self._is_change_conflict(request, object_id, exc):
                raise
            logger.warning("deadlock while saving a membership in the admin; nothing was saved")
            # Drop anything queued during the rolled-back attempt (the success
            # message is queued before COMMIT).
            request._messages = default_storage(request)
            failure = AdminSaveConflict()
        # Second pass, outside the try so it cannot loop: the form is invalid,
        # nothing is saved, the page re-renders with the failure as a form error.
        request._save_rejection = failure
        return super().changeform_view(request, object_id, form_url, extra_context)

    def _is_change_conflict(self, request, object_id, exc):
        """
        A deadlock on an existing membership's POST, with the transaction over.
        Never the add page: only the change form refuses to save on the second
        pass, so re-running an add would be a retry.
        """
        connection = transaction.get_connection(router.db_for_write(self.model))
        return (
            object_id is not None
            and request.method == "POST"
            and is_deadlock(exc)
            and not connection.in_atomic_block
        )

    def save_model(self, request, obj, form, change):
        if not change:
            # Defense in depth: creation must not carry access. The add form has
            # no such fields; if one is ever added this fails loudly.
            if (
                obj.status != Status.PENDING
                or obj.access_level != CompanyMembership.AccessLevel.USER
                or obj.joined_at is not None
            ):
                raise ImproperlyConfigured(
                    "Admin may only create pending/user memberships with no joined_at."
                )
            super().save_model(request, obj, form, change)
            # Record the starting access level (same transaction as the add), so
            # the baseline is a fact. Recorded as the operator if they hold the
            # operator permission, otherwise as the system.
            operator = request.user.is_active and request.user.has_perm(OPERATOR_PERMISSION)
            record_membership_created(
                Actor.django_admin(request.user) if operator else Actor.system(), obj
            )
            return

        # Change: never super().save_model()/obj.save(). The form carries the
        # desired values; the DB carries the truth; the services decide.
        cleaned = form.cleaned_data
        current_level, current_status = (
            CompanyMembership.objects.filter(pk=obj.pk)
            .values_list("access_level", "status")
            .get()
        )
        steps = plan_steps(
            current_level, current_status,
            cleaned.get("access_level"), cleaned.get("status"),
        )
        try:
            with transaction.atomic():
                apply_steps(request.user, obj.pk, steps)
        except (AccessDenied, AccessValidationError) as exc:
            # NOT swallowed: re-raised so Django's atomic block rolls back and
            # log_change()/response_change() are skipped.
            raise rejection_from(exc) from exc
        obj.refresh_from_db()

    def save_related(self, request, form, formsets, change):
        try:
            super().save_related(request, form, formsets, change)
        except (AccessDenied, ValidationError) as exc:
            raise rejection_from(exc) from exc


# --- read-only registrations ---------------------------------------------


class ReadOnlyAdmin(admin.ModelAdmin):
    """No add/change/delete and no actions for anyone, superusers included."""

    actions = None
    list_editable = ()
    save_as = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Permission)
class PermissionAdmin(ReadOnlyAdmin):
    list_display = ("code", "module", "action", "kind", "admin_only", "read_only_safe", "is_active")
    list_filter = ("module", "kind", "admin_only", "read_only_safe", "is_active")
    search_fields = ("code", "name")


@admin.register(MembershipPermission)
class MembershipPermissionAdmin(ReadOnlyAdmin):
    list_display = ("membership", "permission", "effect", "value", "company", "created_at")
    list_filter = ("effect", "company")
    list_select_related = ("membership__user", "permission", "company")
    search_fields = ("membership__user__email", "permission__code")


@admin.register(MembershipJobRoleChangeLog)
class MembershipJobRoleChangeLogAdmin(ReadOnlyAdmin):
    """Stage 11.1: job-role changes made through the company API (view only)."""

    list_display = ("created_at", "company", "kind", "target", "job_role", "source", "actor", "operator")
    list_filter = ("source", "kind", "company")
    list_select_related = ("company", "target__user", "job_role", "actor__user", "operator")
    search_fields = ("target__user__email", "operator__email")
    date_hierarchy = "created_at"


@admin.register(AccessChangeLog)
class AccessChangeLogAdmin(ReadOnlyAdmin):
    list_display = (
        "created_at", "company", "kind", "target", "old_value", "new_value",
        "source", "actor", "operator",
    )
    list_filter = ("source", "kind", "company")
    list_select_related = ("company", "target__user", "actor__user", "operator")
    search_fields = ("target__user__email", "operator__email")
    date_hierarchy = "created_at"
