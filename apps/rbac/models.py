from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from apps.accounts.models import Position
from apps.common.models import TimeStampedModel, UUIDModel

from .catalog import ROLE_POSITIONS, Category

CODE_FORMAT = r"^[a-z][a-z_]*(\.[a-z][a-z_]*)+$"  # e.g. "users.create", "scrub.jobs.view"


class Permission(models.Model):
    """Copy of the code catalog (apps/rbac/catalog.py). Never edited by hand."""

    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, default="")
    category = models.CharField(max_length=20, choices=Category.choices)
    is_feature = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "code"]
        constraints = [
            models.CheckConstraint(condition=Q(code__regex=CODE_FORMAT), name="permission_code_format"),
            models.CheckConstraint(
                condition=Q(category__in=[c for c, _ in Category.choices]),
                name="permission_category_valid",
            ),
        ]

    def __str__(self):
        return self.code


class RoleQuerySet(models.QuerySet):
    def for_user(self, user):
        """Roles the user may SEE: Company Admin all; a Branch Head ONLY his own branch's roles.
        Company roles are Company Admin business (they decide what Branch Heads get)."""
        if user.can_access_all_branches:
            return self
        return self.filter(branch_id=user.branch_id)

    def fitting(self, user):
        """Roles that can be GIVEN to `user`: same position, company role or the user's branch."""
        return self.filter(position=user.position).filter(
            Q(branch__isnull=True) | Q(branch_id=user.branch_id)
        )


class Role(UUIDModel, TimeStampedModel):
    """
    A named bundle of permissions, made for ONE position.
      * company role: branch is NULL  (Company Admin creates; usable in every branch)
      * branch role:  branch is set   (only for Employees of that branch)
    """

    name = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True, default="")
    position = models.CharField(max_length=20, choices=Position.choices)
    branch = models.ForeignKey(
        "branches.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="roles"
    )
    is_system = models.BooleanField(default=False)  # standard roles: editable, never deletable
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    updated_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    objects = RoleQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(condition=~Q(name=""), name="role_name_not_blank"),
            models.CheckConstraint(
                condition=Q(position__in=list(ROLE_POSITIONS)), name="role_position_valid"
            ),
            # Branch roles are made by Branch Heads for THEIR employees only.
            models.CheckConstraint(
                condition=Q(branch__isnull=True) | Q(position=Position.EMPLOYEE),
                name="role_branch_role_is_employee",
            ),
            models.CheckConstraint(
                condition=Q(is_system=False) | Q(branch__isnull=True), name="role_system_is_company"
            ),
            models.UniqueConstraint(
                fields=["position"], condition=Q(is_system=True), name="role_one_system_per_position"
            ),
            # Names are unique per scope, ignoring upper/lower case.
            models.UniqueConstraint(
                Lower("name"), condition=Q(branch__isnull=True), name="role_company_name_ci_unique"
            ),
            models.UniqueConstraint(
                Lower("name"), "branch", condition=Q(branch__isnull=False),
                name="role_branch_name_ci_unique",
            ),
        ]
        indexes = [models.Index(fields=["branch", "position"], name="role_branch_position_idx")]

    def __str__(self):
        return self.name

    @property
    def scope(self) -> str:
        return "company" if self.branch_id is None else "branch"


class RolePermission(models.Model):
    role = models.ForeignKey(Role, on_delete=models.CASCADE, related_name="grants")
    permission = models.ForeignKey(Permission, on_delete=models.PROTECT, related_name="grants")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["role", "permission"], name="rbac_role_permission_unique"),
        ]

    def __str__(self):
        return f"{self.role_id}: {self.permission_id}"


class UserRole(models.Model):
    """A role given to a user. A DB trigger checks that the role fits the user (migration 0005)."""

    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="user_roles")
    # PROTECT: a role cannot be deleted while someone has it.
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name="assignments")
    assigned_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "role"], name="rbac_user_role_unique"),
        ]

    def __str__(self):
        return f"{self.user_id}: {self.role_id}"
