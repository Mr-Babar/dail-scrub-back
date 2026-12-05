from django.contrib import admin

from .models import TcpaApiCall, TcpaCode, TcpaNameSearch, TcpaRemoteJob


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TcpaCode)
class TcpaCodeAdmin(ReadOnlyAdmin):
    list_display = ("id", "kind", "code", "created_at")
    list_filter = ("kind",)
    search_fields = ("code",)


@admin.register(TcpaApiCall)
class TcpaApiCallAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "kind", "numbers_sent", "success", "http_status", "server", "duration_ms", "branch")
    list_filter = ("success", "kind", "server")
    list_select_related = ("branch",)
    show_full_result_count = False


@admin.register(TcpaRemoteJob)
class TcpaRemoteJobAdmin(ReadOnlyAdmin):
    list_display = ("job_key", "state", "numbers", "scrub_job", "submitted_at", "webhook_at", "fetched_at")
    list_filter = ("state",)
    search_fields = ("job_key",)


@admin.register(TcpaNameSearch)
class TcpaNameSearchAdmin(ReadOnlyAdmin):
    list_display = ("phone", "name_key", "status", "reason", "source", "checked_at")
    list_filter = ("status", "source")
    list_select_related = ("reason",)
    search_fields = ("phone", "name_key")  # phone is searched as text: "201232" finds 2012325008
    show_full_result_count = False
