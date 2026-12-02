from rest_framework.routers import SimpleRouter

from .views import BranchViewSet

router = SimpleRouter()  # no browsable API root, no .json suffix routes
router.register("branches", BranchViewSet, basename="branch")
urlpatterns = router.urls
