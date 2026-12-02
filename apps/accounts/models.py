from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q

from apps.common.models import BranchScopedQuerySet, TimeStampedModel, UUIDModel


class Position(models.TextChoices):
    """Fixed. Decides WHERE a user works (branch scope) and WHO IS ABOVE WHOM.
    What a user may DO comes from their custom roles (apps/rbac)."""

    COMPANY_ADMIN = "company_admin", "Company Admin"
    BRANCH_HEAD = "branch_head", "Branch Head"
    EMPLOYEE = "employee", "Employee"


class UserQuerySet(BranchScopedQuerySet):
    def for_user(self, user):
        qs = super().for_user(user)
        # The (separate) super user is invisible to everyone except super users.
        if not user.is_superuser:
            qs = qs.filter(is_superuser=False)
        return qs

    def with_branch(self):
        """Always join the branch: avoids one extra query per user row."""
        return self.select_related("branch")


class UserManager(BaseUserManager.from_queryset(UserQuerySet)):
    use_in_migrations = True

    def _create(self, email, password, **extra):
        if not email:
            raise ValueError("Email is required.")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)  # hashes with Argon2
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        extra.setdefault("position", Position.COMPANY_ADMIN)
        extra.setdefault("name", "Super User")
        return self._create(email, password, **extra)


class User(UUIDModel, TimeStampedModel, AbstractBaseUser, PermissionsMixin):
    name = models.CharField(max_length=150)
    email = models.EmailField(max_length=254, unique=True)  # stored lower-case
    position = models.CharField(max_length=20, choices=Position.choices, default=Position.EMPLOYEE)
    # PROTECT: a branch that still has users cannot be deleted.
    branch = models.ForeignKey(
        "branches.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="users",
    )
    is_deactivated = models.BooleanField(default=False)
    is_staff = models.BooleanField(default=False)  # may open Django admin
    must_change_password = models.BooleanField(default=False)

    # brute-force protection
    failed_login_attempts = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(position__in=Position.values), name="user_position_valid"
            ),
            # Enforced by the DATABASE, not only by Python code:
            models.CheckConstraint(
                condition=(
                    Q(position=Position.COMPANY_ADMIN, branch__isnull=True)
                    | Q(position__in=[Position.BRANCH_HEAD, Position.EMPLOYEE], branch__isnull=False)
                ),
                name="user_branch_matches_position",
            ),
            models.CheckConstraint(
                condition=~Q(email=""), name="user_email_not_blank"
            ),
        ]
        indexes = [
            models.Index(fields=["branch", "position"], name="user_branch_position_idx"),
            models.Index(fields=["branch", "is_deactivated"], name="user_branch_deact_idx"),
            models.Index(fields=["position"], name="user_position_idx"),
            models.Index(fields=["-created_at"], name="user_created_idx"),
        ]

    def __str__(self):
        return f"{self.name} <{self.email}>"

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    # Django treats `is_active` as "may log in".
    @property
    def is_active(self):
        return not self.is_deactivated

    @property
    def can_access_all_branches(self):
        return self.is_superuser or self.position == Position.COMPANY_ADMIN

    @property
    def is_company_admin(self):
        return self.can_access_all_branches

    @property
    def is_branch_head(self):
        return self.position == Position.BRANCH_HEAD

    def is_locked(self, now):
        return self.locked_until is not None and self.locked_until > now
