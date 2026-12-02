from django.contrib import admin

from .models import ScrubFile, ScrubJob


class ReadOnlyAdmin(admin.ModelAdmin):
    """Scrub data is created by the API and the workers only."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ScrubFile)
class ScrubFileAdmin(ReadOnlyAdmin):
    list_display = ("original_name", "branch", "uploaded_by", "file_type", "size_bytes", "created_at", "deleted_at")
    list_filter = ("file_type", "branch")
    list_select_related = ("branch", "uploaded_by")
    exclude = ("file",)  # never offer a link to the private file
    show_full_result_count = False


@admin.register(ScrubJob)
class ScrubJobAdmin(ReadOnlyAdmin):
    list_display = ("id", "type", "status", "branch", "created_by", "valid_count", "processed_count", "created_at")
    list_filter = ("status", "type", "branch")
    list_select_related = ("branch", "created_by")
    show_full_result_count = False
