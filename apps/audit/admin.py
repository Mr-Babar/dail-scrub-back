from django.contrib import admin

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """Read-only: the audit trail can be looked at, never changed."""

    list_display = ("created_at", "action", "actor_email", "target_repr", "branch", "ip")
    list_filter = ("action", "branch")
    search_fields = ("actor_email", "target_repr", "target_id")
    list_select_related = ("branch",)
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
