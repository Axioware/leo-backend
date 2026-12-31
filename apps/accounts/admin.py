from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import BaseInlineFormSet

from apps.deal_settings.defaults import ensure_default_deal_types, ensure_default_move_options
from apps.pipelines.defaults import ensure_default_boards

from .models import Company, CompanyMembership, JobRole, MembershipJobRole, User
from .services import assign_job_role, ensure_default_job_roles, unassign_job_role


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    ordering = ("email",)
    list_display = ("email", "first_name", "last_name", "is_active", "is_staff")
    search_fields = ("email", "first_name", "last_name")
    readonly_fields = ("id", "created_at", "last_login", "email_verified_at", "credentials_version")

    fieldsets = (
        (None, {"fields": ("id", "email", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name", "phone")}),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Important dates", {"fields": ("last_login", "created_at", "email_verified_at", "credentials_version")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
    )


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "status", "timezone", "created_at")
    list_filter = ("status",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    # created_by (Stage 10, step 6) is shown but never editable: clearing it would reset an
    # account's self-service workspace limit.
    readonly_fields = ("id", "created_by", "created_at", "updated_at")
    ordering = ("name",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not change:
            # A company added here starts with the default job roles, like a provisioned one.
            # The admin's change view runs in one transaction, so a failure here also undoes
            # the new company; the helper is idempotent and adds missing roles only.
            ensure_default_job_roles(obj)
            ensure_default_boards(obj)  # Stage L1a: and the default boards and stages
            ensure_default_move_options(obj)  # D2.2c-1: and the default move-form options
            ensure_default_deal_types(obj)  # D2.2c-2: and the default deal types

    def has_delete_permission(self, request, obj=None):
        # Companies are suspended, never deleted (history must be preserved).
        return False


@admin.register(JobRole)
class JobRoleAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "company", "is_active", "created_at")
    list_filter = ("is_active", "company")
    search_fields = ("name", "slug", "company__name")
    autocomplete_fields = ("company",)
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("id", "created_at", "updated_at")

    def get_readonly_fields(self, request, obj=None):
        # A role never moves to another company (assignments depend on it).
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "company") if obj else fields

    def has_delete_permission(self, request, obj=None):
        # Deactivate (is_active=False) instead of deleting.
        return False


class MembershipJobRoleForm(forms.ModelForm):
    class Meta:
        model = MembershipJobRole
        fields = ("job_role",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.instance._state.adding:
            # An existing assignment cannot be re-pointed to another role: a
            # disabled field ignores whatever is posted. To change a role,
            # delete the row and add a new one.
            self.fields["job_role"].disabled = True


class MembershipJobRoleFormSet(BaseInlineFormSet):
    """
    Validates against the membership as edited in THIS submission and writes
    through the assignment service.

    ModelAdmin validates the membership form first, so ``self.instance`` here
    already carries the submitted (not yet saved) status. For new rows Django
    assigns that in-memory membership to each inline form's instance while it
    validates, so the model rule rejects "set to removed + add a role" in one
    submission (covered by a regression test). Deleting an existing assignment
    in the same submission is not covered by that mechanism, hence clean().
    """

    def clean(self):
        super().clean()
        if self.instance.status != CompanyMembership.Status.REMOVED:
            return
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE") and form.instance.pk:
                raise ValidationError(
                    "Job role assignments of a removed membership are history "
                    "and cannot be deleted.",
                    code="membership_removed",
                )

    def save_new(self, form, commit=True):
        # Service call: locks, validates and handles duplicates/races.
        assignment, _ = assign_job_role(self.instance, form.cleaned_data["job_role"])
        return assignment

    def delete_existing(self, obj, commit=True):
        if commit:
            unassign_job_role(self.instance, obj.job_role)


class MembershipJobRoleInline(admin.TabularInline):
    """
    Assign job roles to a membership.

    * New assignments offer only ACTIVE roles of the membership's own company
      (the model and the database enforce the same rules).
    * A role that is already assigned stays visible even if it was deactivated
      since, so existing rows keep rendering and saving.
    * For a removed membership the assignments are history: shown read-only,
      with no adding and no deleting.

    This inline is a convenience for administrators. Application code must use
    apps.accounts.services.assign_job_role()/unassign_job_role().
    """

    model = MembershipJobRole
    form = MembershipJobRoleForm
    formset = MembershipJobRoleFormSet
    fields = ("job_role", "created_at")
    readonly_fields = ("created_at",)
    extra = 0

    @staticmethod
    def _is_removed(membership):
        return (
            membership is not None
            and membership.status == CompanyMembership.Status.REMOVED
        )

    def get_formset(self, request, obj=None, **kwargs):
        # formfield_for_foreignkey does not receive the parent object, so keep
        # it on the request for the duration of this request.
        request._membership_for_inline = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "job_role":
            membership = getattr(request, "_membership_for_inline", None)
            if membership is None:
                kwargs["queryset"] = JobRole.objects.none()
            else:
                kwargs["queryset"] = JobRole.objects.filter(
                    Q(is_active=True)
                    | Q(
                        pk__in=membership.job_role_assignments.values("job_role_id")
                    ),
                    company_id=membership.company_id,
                )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "job_role") if self._is_removed(obj) else fields

    def has_add_permission(self, request, obj=None):
        # Save the membership first so its company is known; removed
        # memberships get no new assignments.
        return (
            obj is not None
            and not self._is_removed(obj)
            and super().has_add_permission(request, obj)
        )

    def has_delete_permission(self, request, obj=None):
        return not self._is_removed(obj) and super().has_delete_permission(
            request, obj
        )


# CompanyMembershipAdmin lives in apps/access/admin.py: it changes access level
# and status through the access services, and access depends on accounts (not
# the other way round).
