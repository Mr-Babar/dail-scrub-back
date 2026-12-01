from apps.accounts.models import Role, User
from apps.branches.models import Branch

PASSWORD = "Str0ng-Test-Passw0rd!"


def make_branch(name="Lahore", **extra):
    return Branch.objects.create(name=name, **extra)


def make_user(email, role=Role.EMPLOYEE, branch=None, **extra):
    extra.setdefault("name", email.split("@")[0])
    return User.objects.create_user(email=email, password=PASSWORD, role=role, branch=branch, **extra)
