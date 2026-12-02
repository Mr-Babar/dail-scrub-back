from django.urls import path

from .views import AreaCodeListView, BankDownloadLinkView, BankListView, BankSummaryView, UsageView

urlpatterns = [
    path("bla/bank/", BankListView.as_view(), name="bla-bank"),
    path("bla/bank/summary/", BankSummaryView.as_view(), name="bla-bank-summary"),
    path("bla/bank/download-link/", BankDownloadLinkView.as_view(), name="bla-bank-download-link"),
    path("bla/area-codes/", AreaCodeListView.as_view(), name="bla-area-codes"),
    path("bla/usage/", UsageView.as_view(), name="bla-usage"),
]
