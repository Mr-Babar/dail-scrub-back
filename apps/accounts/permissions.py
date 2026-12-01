from rest_framework.permissions import SAFE_METHODS, BasePermission

from .policies import can_manage_users


class IsCompanyAdminOrReadOnly(BasePermission):
    """Everyone logged in may read (the queryset already hides other branches);
    only Company Admin / super user may write."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        return request.method in SAFE_METHODS or user.can_access_all_branches


class CanManageUsers(BasePermission):
    """Company Admin and Branch Head only. Employees get 403 on /users/."""

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and can_manage_users(user))


class HasXRequestedWith(BasePermission):
    """
    CSRF defence for the cookie based endpoints (refresh / logout).
    A browser cannot add a custom header to a cross-site form post, and a
    cross-site fetch with it triggers a CORS pre-flight that our allow-list rejects.
    """

    message = "Missing X-Requested-With header."

    def has_permission(self, request, view):
        return request.headers.get("X-Requested-With") == "XMLHttpRequest"
