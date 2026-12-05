from django.urls import path

from .views import TcpaUsageView, TcpaWebhookView

urlpatterns = [
    path("tcpa/webhook/", TcpaWebhookView.as_view(), name="tcpa-webhook"),
    path("tcpa/usage/", TcpaUsageView.as_view(), name="tcpa-usage"),
]
