from rest_framework.routers import SimpleRouter

from .views import AuditLogViewSet

router = SimpleRouter()  # no browsable API root, no .json suffix routes
router.register("audit", AuditLogViewSet, basename="audit")
urlpatterns = router.urls
