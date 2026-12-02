from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import ChangePasswordView, LoginView, LogoutView, MeView, RefreshView, UserViewSet

router = SimpleRouter()  # no browsable API root, no .json suffix routes
router.register("users", UserViewSet, basename="user")

urlpatterns = [
    path("auth/login/", LoginView.as_view(), name="auth-login"),
    path("auth/refresh/", RefreshView.as_view(), name="auth-refresh"),
    path("auth/logout/", LogoutView.as_view(), name="auth-logout"),
    path("auth/me/", MeView.as_view(), name="auth-me"),
    path("auth/change-password/", ChangePasswordView.as_view(), name="auth-change-password"),
    *router.urls,
]
