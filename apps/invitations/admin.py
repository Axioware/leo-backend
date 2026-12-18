"""Read-only Django admin for invitations. Never shows the token digest; changes nothing."""

from django.contrib import admin

from .models import Invitation


@admin.register(Invitation)
class InvitationAdmin(admin.ModelAdmin):
    list_display = ("email", "company", "state", "access_level", "expires_at", "created_at")
    list_filter = ("state", "access_level")
    search_fields = ("email",)
    actions = None
    fields = (
        "company", "email", "invited_by", "access_level", "permissions", "state",
        "expires_at", "email_sent_at", "accepted_at", "membership", "revoked_at",
        "revoked_by", "created_at",
    )  # token_digest is deliberately absent
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
