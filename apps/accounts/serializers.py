from django.contrib.auth.password_validation import validate_password
from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from apps.branches.models import Branch
from apps.branches.serializers import BranchSummarySerializer
from apps.rbac.models import Role
from apps.rbac.services import effective_permissions, role_summaries

from .models import Position, User
from .policies import can_manage, manageable_positions

_ROLE_SUMMARY = inline_serializer(
    "RoleSummary", {"id": serializers.UUIDField(), "name": serializers.CharField()}, many=True
)


# ---------------------------------------------------------------- read
class UserSerializer(serializers.ModelSerializer):
    """The ONE user shape the API returns."""

    branch = BranchSummarySerializer(read_only=True)
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "name",
            "email",
            "position",
            "branch",
            "roles",
            "is_deactivated",
            "must_change_password",
            "created_at",
            "last_login",
        )
        read_only_fields = fields

    @extend_schema_field(_ROLE_SUMMARY)
    def get_roles(self, obj) -> list:
        return role_summaries(obj)  # uses the list prefetch when present: no query per row


class MeSerializer(UserSerializer):
    """The logged-in user (login / refresh / me): adds the effective permission codes."""

    permissions = serializers.SerializerMethodField()

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ("permissions",)
        read_only_fields = fields

    def get_permissions(self, obj) -> list[str]:
        return sorted(effective_permissions(obj))


class ManagedUserSerializer(UserSerializer):
    """User rows in /users/: adds what the CALLER may do with this row, decided by the server."""

    abilities = serializers.SerializerMethodField()

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ("abilities",)
        read_only_fields = fields

    @extend_schema_field(
        inline_serializer(
            "UserAbilities",
            {
                "edit": serializers.BooleanField(),
                "deactivate": serializers.BooleanField(),
                "manage_roles": serializers.BooleanField(),
            },
        )
    )
    def get_abilities(self, obj) -> dict:
        actor = self.context["request"].user
        perms = effective_permissions(actor)  # remembered for the request: no query per row
        manageable = can_manage(actor, obj)
        return {
            "edit": manageable and "users.update" in perms,
            "deactivate": manageable and "users.deactivate" in perms,
            "manage_roles": manageable and "roles.assign" in perms,
        }


# ---------------------------------------------------------------- auth
class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(max_length=128, trim_whitespace=False, write_only=True)


class MeUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("name",)

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        return value


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(max_length=128, trim_whitespace=False)
    new_password = serializers.CharField(max_length=128, trim_whitespace=False)

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate(self, attrs):
        user = self.context["request"].user
        if attrs["current_password"] == attrs["new_password"]:
            raise serializers.ValidationError(
                {"new_password": ["New password must be different from the current one."]}
            )
        try:
            validate_password(attrs["new_password"], user=user)
        except Exception as exc:  # django ValidationError -> DRF format
            raise serializers.ValidationError({"new_password": list(exc.messages)})
        return attrs


# ---------------------------------------------------------------- user management
_active_branches = Branch.objects.filter(is_active=True)


class _PositionBranchRules:
    """Shared validation of position + branch against the acting user (hierarchy + scope)."""

    def _check_position_and_branch(self, actor, position, branch):
        if position not in manageable_positions(actor):
            raise serializers.ValidationError(
                {"position": ["You are not allowed to assign this position."]}
            )

        if position == Position.COMPANY_ADMIN:
            if branch is not None:
                raise serializers.ValidationError(
                    {"branch": ["A Company Admin cannot belong to a branch."]}
                )
            return None

        if not actor.can_access_all_branches:
            # Branch Head: always his own branch, whatever the client sent.
            if branch is not None and branch.pk != actor.branch_id:
                raise serializers.ValidationError({"branch": ["You can only use your own branch."]})
            return actor.branch

        if branch is None:
            raise serializers.ValidationError({"branch": ["Branch is required for this position."]})
        return branch


class UserCreateSerializer(_PositionBranchRules, serializers.ModelSerializer):
    branch = serializers.PrimaryKeyRelatedField(
        queryset=_active_branches, required=False, allow_null=True
    )
    password = serializers.CharField(write_only=True, max_length=128, trim_whitespace=False)
    # Omitted = the standard role of the position. Fit + ceiling are checked by the service.
    roles = serializers.PrimaryKeyRelatedField(
        queryset=Role.objects.all(), many=True, required=False, write_only=True
    )

    class Meta:
        model = User
        fields = ("name", "email", "position", "branch", "password", "roles")
        extra_kwargs = {"position": {"required": True}}

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        return value

    def validate_email(self, value):
        value = value.strip().lower()
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def validate(self, attrs):
        actor = self.context["request"].user
        attrs["branch"] = self._check_position_and_branch(
            actor, attrs["position"], attrs.get("branch")
        )
        try:
            validate_password(
                attrs["password"], user=User(email=attrs["email"], name=attrs["name"])
            )
        except Exception as exc:
            raise serializers.ValidationError({"password": list(exc.messages)})
        return attrs

    def to_representation(self, instance):
        return ManagedUserSerializer(instance, context=self.context).data


class UserUpdateSerializer(_PositionBranchRules, serializers.ModelSerializer):
    """PATCH only. Email never changes. Branch Head may change `name` only."""

    branch = serializers.PrimaryKeyRelatedField(
        queryset=_active_branches, required=False, allow_null=True
    )

    class Meta:
        model = User
        fields = ("name", "position", "branch")

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        return value

    def validate(self, attrs):
        actor = self.context["request"].user
        target = self.instance
        if not can_manage(actor, target):
            raise serializers.ValidationError("You are not allowed to change this user.")

        if "position" in attrs or "branch" in attrs:
            if not actor.can_access_all_branches:
                changed = attrs.get("position", target.position) != target.position or (
                    "branch" in attrs
                    and (attrs["branch"].pk if attrs["branch"] else None) != target.branch_id
                )
                if changed:
                    raise serializers.ValidationError(
                        "Only a Company Admin can change position or branch."
                    )
            position = attrs.get("position", target.position)
            branch = attrs["branch"] if "branch" in attrs else target.branch
            attrs["position"] = position
            attrs["branch"] = self._check_position_and_branch(actor, position, branch)
        return attrs

    def to_representation(self, instance):
        return ManagedUserSerializer(instance, context=self.context).data
