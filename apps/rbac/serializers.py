from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from apps.accounts.models import Position
from apps.branches.models import Branch
from apps.branches.serializers import BranchSummarySerializer

from . import services
from .catalog import BY_CODE
from .models import Permission, Role


class PermissionSerializer(serializers.ModelSerializer):
    allowed_positions = serializers.SerializerMethodField()

    class Meta:
        model = Permission
        fields = ("code", "name", "description", "category", "is_feature", "allowed_positions")
        read_only_fields = fields

    def get_allowed_positions(self, obj) -> list[str]:
        d = BY_CODE.get(obj.code)
        return sorted(d.allowed_positions) if d else []


class RoleSerializer(serializers.ModelSerializer):
    """Read shape of a role. Expects `services.roles_with_details()` (no query per row)."""

    branch = BranchSummarySerializer(read_only=True)
    scope = serializers.CharField(read_only=True)
    permissions = serializers.SerializerMethodField()
    user_count = serializers.SerializerMethodField()
    abilities = serializers.SerializerMethodField()

    class Meta:
        model = Role
        fields = (
            "id", "name", "description", "position", "scope", "branch", "permissions",
            "user_count", "is_system", "abilities", "created_at", "updated_at",
        )
        read_only_fields = fields

    def get_permissions(self, obj) -> list[str]:
        return services.role_codes(obj)

    def get_user_count(self, obj) -> int:
        count = getattr(obj, "user_count", None)
        return obj.assignments.count() if count is None else count

    @extend_schema_field(
        inline_serializer(
            "RoleAbilities",
            {"edit": serializers.BooleanField(), "delete": serializers.BooleanField(),
             "assign": serializers.BooleanField()},
        )
    )
    def get_abilities(self, obj) -> dict:
        return services.role_abilities(self.context["request"].user, obj)


class RoleCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=80)
    description = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    position = serializers.ChoiceField(
        choices=[Position.BRANCH_HEAD, Position.EMPLOYEE], default=Position.EMPLOYEE
    )
    branch = serializers.PrimaryKeyRelatedField(
        queryset=Branch.objects.all(), required=False, allow_null=True, default=None
    )
    permissions = serializers.ListField(
        child=serializers.CharField(max_length=64), allow_empty=True, max_length=200
    )


class RoleUpdateSerializer(serializers.Serializer):
    """position and branch can never change after creation."""

    name = serializers.CharField(max_length=80, required=False)
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    permissions = serializers.ListField(
        child=serializers.CharField(max_length=64), allow_empty=True, max_length=200, required=False
    )


class UserRolesStateSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    roles = RoleSerializer(many=True)
    effective = serializers.ListField(child=serializers.CharField())
    can_change = serializers.ListField(child=serializers.UUIDField())


class UserRolesUpdateSerializer(serializers.Serializer):
    roles = serializers.ListField(child=serializers.UUIDField(), allow_empty=True, max_length=100)
