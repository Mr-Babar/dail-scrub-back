"""
Who is allowed to manage whom. Pure functions, no database access, so they are
easy to read and to test. Every serializer / view uses these, never its own rules.
"""
from .models import Role

_MANAGEABLE = {
    Role.COMPANY_ADMIN: {Role.BRANCH_HEAD, Role.EMPLOYEE},
    Role.BRANCH_HEAD: {Role.EMPLOYEE},
    Role.EMPLOYEE: set(),
}


def manageable_roles(actor) -> set:
    """Roles the actor may create / edit / deactivate."""
    if actor.is_superuser:
        return set(Role.values)  # only the super user can create Company Admins
    return _MANAGEABLE[actor.role]


def can_manage_users(actor) -> bool:
    return bool(manageable_roles(actor))


def can_manage(actor, target) -> bool:
    """May `actor` change `target`? Never yourself, only lower ranks, only your branch."""
    if actor.pk == target.pk:
        return False
    if target.is_superuser and not actor.is_superuser:
        return False
    if target.role not in manageable_roles(actor):
        return False
    if actor.can_access_all_branches:
        return True
    return target.branch_id is not None and target.branch_id == actor.branch_id
