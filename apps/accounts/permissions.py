"""
Access rules for the whole API live in apps/rbac (permission codes).
Only the CSRF guard for the cookie based auth endpoints stays here.
"""
from rest_framework.permissions import BasePermission


class HasXRequestedWith(BasePermission):
    """
    CSRF defence for the cookie based endpoints (refresh / logout).
    A browser cannot add a custom header to a cross-site form post, and a
    cross-site fetch with it triggers a CORS pre-flight that our allow-list rejects.
    """

    message = "Missing X-Requested-With header."

    def has_permission(self, request, view):
        return request.headers.get("X-Requested-With") == "XMLHttpRequest"
