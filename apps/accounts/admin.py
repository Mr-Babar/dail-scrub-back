from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import BaseUserCreationForm, UserChangeForm

from .models import User


class AdminUserCreationForm(BaseUserCreationForm):
    class Meta:
        model = User
        fields = ("email", "name", "position", "branch")


class AdminUserChangeForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    form = AdminUserChangeForm
    add_form = AdminUserCreationForm
    ordering = ("-created_at",)
    list_display = ("email", "name", "position", "branch", "is_deactivated", "created_at")
    list_filter = ("position", "branch", "is_deactivated", "is_superuser")
    search_fields = ("email", "name")
    list_select_related = ("branch",)
    autocomplete_fields = ("branch",)
    readonly_fields = ("id", "created_at", "updated_at", "last_login", "created_by")
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Profile", {"fields": ("name", "position", "branch", "is_deactivated", "must_change_password")}),
        ("Security", {"fields": ("failed_login_attempts", "locked_until")}),
        ("Permissions", {"fields": ("is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Audit", {"fields": ("id", "created_at", "updated_at", "last_login", "created_by")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "name", "position", "branch", "password1", "password2"),
            },
        ),
    )

    def has_delete_permission(self, request, obj=None):
        # Users are deactivated, never deleted (their audit history must stay).
        return False
