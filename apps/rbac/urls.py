from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import PermissionCatalogView, RoleViewSet

router = SimpleRouter()  # no browsable API root, no .json suffix routes
router.register("roles", RoleViewSet, basename="role")

urlpatterns = [
    path("permissions/", PermissionCatalogView.as_view(), name="permission-catalog"),
    *router.urls,
]
