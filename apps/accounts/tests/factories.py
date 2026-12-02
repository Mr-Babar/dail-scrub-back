from apps.accounts.models import Position, User
from apps.branches.models import Branch
from apps.rbac.models import Permission, Role, RolePermission, UserRole

PASSWORD = "Str0ng-Test-Passw0rd!"


def make_branch(name="Lahore", **extra):
    return Branch.objects.create(name=name, **extra)


def make_user(email, position=Position.EMPLOYEE, branch=None, standard_role=True, **extra):
    """Like a real user: gets the standard role of the position (unless standard_role=False)."""
    extra.setdefault("name", email.split("@")[0])
    user = User.objects.create_user(
        email=email, password=PASSWORD, position=position, branch=branch, **extra
    )
    if standard_role and position != Position.COMPANY_ADMIN:
        UserRole.objects.create(user=user, role=standard_role_for(position))
    return user


def standard_role_for(position) -> Role:
    return Role.objects.get(is_system=True, position=position)


def make_role(name, codes, position=Position.EMPLOYEE, branch=None):
    role = Role.objects.create(name=name, position=position, branch=branch)
    RolePermission.objects.bulk_create(
        [RolePermission(role=role, permission=p) for p in Permission.objects.filter(code__in=codes)]
    )
    return role


def give_role(user, role):
    UserRole.objects.create(user=user, role=role)
