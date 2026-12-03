from django.contrib import admin

from .models import CompanySettings


@admin.register(CompanySettings)
class CompanySettingsAdmin(admin.ModelAdmin):
    """Changed in the app (validated, images re-drawn, audited); read-only here."""

    list_display = ("name", "primary_color", "updated_at", "updated_by")
    exclude = ("logo", "favicon")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
