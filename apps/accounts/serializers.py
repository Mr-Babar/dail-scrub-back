from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers

from apps.branches.models import Branch
from apps.branches.serializers import BranchSummarySerializer

from .models import Role, User
from .policies import can_manage, manageable_roles


# ---------------------------------------------------------------- read
class UserSerializer(serializers.ModelSerializer):
    """The ONE user shape the API returns (see plan 8.3)."""

    branch = BranchSummarySerializer(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "name",
            "email",
            "role",
            "branch",
            "is_deactivated",
            "must_change_password",
            "created_at",
            "last_login",
        )
        read_only_fields = fields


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


class _RoleBranchRules:
    """Shared validation of role + branch against the acting user."""

    def _check_role_and_branch(self, actor, role, branch):
        if role not in manageable_roles(actor):
            raise serializers.ValidationError({"role": ["You are not allowed to assign this role."]})

        if role == Role.COMPANY_ADMIN:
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
            raise serializers.ValidationError({"branch": ["Branch is required for this role."]})
        return branch


class UserCreateSerializer(_RoleBranchRules, serializers.ModelSerializer):
    branch = serializers.PrimaryKeyRelatedField(
        queryset=_active_branches, required=False, allow_null=True
    )
    password = serializers.CharField(write_only=True, max_length=128, trim_whitespace=False)

    class Meta:
        model = User
        fields = ("name", "email", "role", "branch", "password")
        extra_kwargs = {"role": {"required": True}}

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
        attrs["branch"] = self._check_role_and_branch(actor, attrs["role"], attrs.get("branch"))
        try:
            validate_password(
                attrs["password"], user=User(email=attrs["email"], name=attrs["name"])
            )
        except Exception as exc:
            raise serializers.ValidationError({"password": list(exc.messages)})
        return attrs

    def to_representation(self, instance):
        return UserSerializer(instance, context=self.context).data


class UserUpdateSerializer(_RoleBranchRules, serializers.ModelSerializer):
    """PATCH only. Email never changes. Branch Head may change `name` only."""

    branch = serializers.PrimaryKeyRelatedField(
        queryset=_active_branches, required=False, allow_null=True
    )

    class Meta:
        model = User
        fields = ("name", "role", "branch")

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

        touches_role_or_branch = "role" in attrs or "branch" in attrs
        if touches_role_or_branch:
            if not actor.can_access_all_branches:
                changed = attrs.get("role", target.role) != target.role or (
                    "branch" in attrs
                    and (attrs["branch"].pk if attrs["branch"] else None) != target.branch_id
                )
                if changed:
                    raise serializers.ValidationError(
                        "Only a Company Admin can change role or branch."
                    )
            role = attrs.get("role", target.role)
            branch = attrs["branch"] if "branch" in attrs else target.branch
            attrs["role"] = role
            attrs["branch"] = self._check_role_and_branch(actor, role, branch)
        return attrs

    def to_representation(self, instance):
        return UserSerializer(instance, context=self.context).data
