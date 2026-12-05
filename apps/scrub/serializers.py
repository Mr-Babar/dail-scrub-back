from rest_framework import serializers

from apps.rbac import services as rbac

from . import services
from .models import ScrubFile, ScrubJob

COST_FIELDS = ("from_cache_count", "from_api_count")


class _Ref(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ScrubFileSerializer(serializers.ModelSerializer):
    branch = _Ref(read_only=True)

    class Meta:
        model = ScrubFile
        fields = [
            "id", "original_name", "file_type", "size_bytes", "has_header", "columns", "preview",
            "branch", "created_at",
        ]
        read_only_fields = fields


class _FileRef(serializers.Serializer):
    id = serializers.UUIDField()
    original_name = serializers.CharField()


class ScrubJobSerializer(serializers.ModelSerializer):
    branch = _Ref(read_only=True)
    created_by = _Ref(read_only=True)
    file = _FileRef(read_only=True, allow_null=True)
    phone_column_name = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()
    results_available = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()

    class Meta:
        model = ScrubJob
        fields = [
            "id", "type", "status", "features", "branch", "created_by", "file", "phone_column", "contact_name",
            "phone_column_name", "total_rows", "empty_count", "invalid_count", "duplicate_count",
            "valid_count", "processed_count", "clean_count", "flagged_count", "error_count",
            *COST_FIELDS, "progress", "error_message", "results_available", "can_cancel",
            "created_at", "started_at", "finished_at",
        ]
        read_only_fields = fields

    def _user(self):
        return self.context["request"].user

    def _show_cost(self) -> bool:
        # Cost numbers only for users with bla.usage.view (plan 03, decision 5).
        if "_show_cost" not in self.context:
            self.context["_show_cost"] = rbac.has_permissions(self._user(), ["bla.usage.view"])
        return self.context["_show_cost"]

    def get_phone_column_name(self, job):
        if job.file_id is None or job.phone_column is None:
            return None
        cols = job.file.columns
        return cols[job.phone_column] if job.phone_column < len(cols) else None

    def get_progress(self, job):
        if job.valid_count == 0:
            return 100 if not job.is_running else 0
        return min(100, int(job.processed_count * 100 / job.valid_count))

    def get_results_available(self, job):
        return services.results_available(job)

    def get_can_cancel(self, job):
        return job.is_running and services.can_cancel(self._user(), job)

    def to_representation(self, job):
        data = super().to_representation(job)
        if not self._show_cost():
            for field in COST_FIELDS:
                data.pop(field, None)  # never sent, not even hidden
        return data


class UploadSerializer(serializers.Serializer):
    file = serializers.FileField(allow_empty_file=False)
    branch = serializers.UUIDField(required=False, allow_null=True)


class StartJobSerializer(serializers.Serializer):
    file = serializers.UUIDField()
    phone_column = serializers.IntegerField(min_value=0, max_value=1000)
    features = serializers.ListField(child=serializers.CharField(max_length=20), max_length=5)


class SingleSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=64, trim_whitespace=True, allow_blank=True)
    contact_name = serializers.CharField(max_length=150, required=False, allow_blank=True, trim_whitespace=True)
    features = serializers.ListField(child=serializers.CharField(max_length=20), max_length=5)
    branch = serializers.UUIDField(required=False, allow_null=True)


class DownloadLinkSerializer(serializers.Serializer):
    type = serializers.CharField(max_length=10)


class DownloadLinkResponse(serializers.Serializer):
    url = serializers.CharField()
    expires_in = serializers.IntegerField()
