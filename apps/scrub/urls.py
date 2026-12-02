from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import DownloadView, FeatureListView, FileUploadView, ScrubJobViewSet, SingleCheckView

router = SimpleRouter()
router.register("scrub/jobs", ScrubJobViewSet, basename="scrub-job")

urlpatterns = [
    path("scrub/features/", FeatureListView.as_view(), name="scrub-features"),
    path("scrub/files/", FileUploadView.as_view(), name="scrub-file-upload"),
    path("scrub/single/", SingleCheckView.as_view(), name="scrub-single"),
    path("scrub/downloads/<str:token>/", DownloadView.as_view(), name="scrub-download"),
    *router.urls,
]
