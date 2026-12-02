"""
Hierarchy: who is allowed to manage whom, based on POSITION (rank).
Pure functions, no database access. What a user may DO is decided by RBAC (apps/rbac).
"""
from .models import Position

_MANAGEABLE = {
    Position.COMPANY_ADMIN: {Position.BRANCH_HEAD, Position.EMPLOYEE},
    Position.BRANCH_HEAD: {Position.EMPLOYEE},
    Position.EMPLOYEE: set(),
}


def manageable_positions(actor) -> set:
    """Positions the actor may create / edit / deactivate."""
    if actor.is_superuser:
        return set(Position.values)  # only the super user can create Company Admins
    return _MANAGEABLE[actor.position]


def can_manage(actor, target) -> bool:
    """May `actor` change `target`? Never yourself, only lower ranks, only your branch."""
    if actor.pk == target.pk:
        return False
    if target.is_superuser and not actor.is_superuser:
        return False
    if target.position not in manageable_positions(actor):
        return False
    if actor.can_access_all_branches:
        return True
    return target.branch_id is not None and target.branch_id == actor.branch_id
