from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from apps.branches.serializers import BranchSummarySerializer

from .models import AuditLog


class AuditLogSerializer(serializers.ModelSerializer):
    actor = serializers.SerializerMethodField()
    branch = BranchSummarySerializer(read_only=True)

    class Meta:
        model = AuditLog
        fields = (
            "id",
            "action",
            "actor",
            "target_type",
            "target_id",
            "target_repr",
            "branch",
            "changes",
            "ip",
            "created_at",
        )
        read_only_fields = fields

    @extend_schema_field(
        inline_serializer("AuditActor", {"id": serializers.UUIDField(), "email": serializers.EmailField()}, allow_null=True)
    )
    def get_actor(self, obj):
        # actor_id + the email snapshot: no extra query per row.
        if obj.actor_id is None:
            return None
        return {"id": str(obj.actor_id), "email": obj.actor_email}
