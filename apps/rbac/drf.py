"""
RBACPermission: the DEFAULT permission class of the whole API (settings.py).

Every view declares what each action needs:

    required_permissions = {
        "list": "users.view",              # one code
        "create": ("users.create",),       # all codes in the tuple are required
        "me": AUTHENTICATED,               # any logged-in user
    }

ViewSets use action names, plain APIViews use lower-case HTTP methods.
An action that is NOT declared is DENIED (secure by default) and logged as an error.
"""
import logging

from rest_framework.permissions import BasePermission

from . import services
from .exceptions import PermissionMissing

log = logging.getLogger("security")

AUTHENTICATED = object()  # sentinel: any logged-in user, no specific permission


def _action_key(request, view):
    action = getattr(view, "action", None)
    if action:
        return action
    method = request.method.lower()
    return "get" if method == "head" else method


class RBACPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False  # -> 401
        services.reset_cache(user)  # fresh permissions for every request

        if request.method == "OPTIONS":
            return True  # schema metadata only

        method = request.method.lower()
        if method not in view.http_method_names or getattr(view, method, None) is None:
            return True  # the view has no such handler: DRF answers 405 Method Not Allowed

        key = _action_key(request, view)
        mapping = getattr(view, "required_permissions", None) or {}
        if key not in mapping:
            log.error("rbac_undeclared view=%s action=%s -> denied", type(view).__name__, key)
            raise PermissionMissing(set(), detail="This action is not available.")

        needed = mapping[key]
        if needed is AUTHENTICATED:
            return True
        codes = (needed,) if isinstance(needed, str) else tuple(needed)
        services.require_permissions(user, codes)
        return True
