from django.contrib import admin

from .models import BlaApiCall, BlaCountry, BlaReason


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BlaReason)
class BlaReasonAdmin(ReadOnlyAdmin):
    list_display = ("id", "code", "created_at")
    search_fields = ("code",)


@admin.register(BlaCountry)
class BlaCountryAdmin(ReadOnlyAdmin):
    list_display = ("id", "code", "created_at")
    search_fields = ("code",)


@admin.register(BlaApiCall)
class BlaApiCallAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "kind", "numbers_sent", "success", "http_status", "duration_ms", "branch")
    list_filter = ("success", "kind")
    list_select_related = ("branch",)
    show_full_result_count = False
