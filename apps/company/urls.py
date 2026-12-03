from django.urls import path

from .views import CompanySettingsView, FaviconView, LogoView, PublicConfigView

urlpatterns = [
    path("config/", PublicConfigView.as_view(), name="public-config"),
    path("config/logo/", LogoView.as_view(), name="public-logo"),
    path("config/favicon/", FaviconView.as_view(), name="public-favicon"),
    path("company/settings/", CompanySettingsView.as_view(), name="company-settings"),
]
