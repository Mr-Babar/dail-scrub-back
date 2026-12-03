from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import AreaCodeListView, BankListView, BankSummaryView, ExportViewSet, UsageView

router = SimpleRouter()
router.register("bla/bank/exports", ExportViewSet, basename="bla-export")

urlpatterns = [
    path("bla/bank/", BankListView.as_view(), name="bla-bank"),
    path("bla/bank/summary/", BankSummaryView.as_view(), name="bla-bank-summary"),
    path("bla/area-codes/", AreaCodeListView.as_view(), name="bla-area-codes"),
    path("bla/usage/", UsageView.as_view(), name="bla-usage"),
    *router.urls,
]
