from django.contrib import admin

from .models import Permission, Role, RolePermission, UserRole


class ReadOnlyAdmin(admin.ModelAdmin):
    """RBAC data is changed through the API (validated, ceiling-checked and audited), never by hand."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Permission)
class PermissionAdmin(ReadOnlyAdmin):
    list_display = ("code", "name", "category", "is_feature", "is_active")
    list_filter = ("category", "is_feature", "is_active")
    search_fields = ("code", "name")


class RolePermissionInline(admin.TabularInline):
    model = RolePermission
    extra = 0
    can_delete = False
    readonly_fields = ("permission", "created_at")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Role)
class RoleAdmin(ReadOnlyAdmin):
    list_display = ("name", "position", "branch", "is_system", "created_at")
    list_filter = ("position", "is_system", "branch")
    search_fields = ("name",)
    list_select_related = ("branch",)
    inlines = [RolePermissionInline]


@admin.register(UserRole)
class UserRoleAdmin(ReadOnlyAdmin):
    list_display = ("user", "role", "assigned_by", "created_at")
    list_filter = ("role",)
    search_fields = ("user__email", "role__name")
    list_select_related = ("user", "role", "assigned_by")
