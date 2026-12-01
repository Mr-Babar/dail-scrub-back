from django.conf import settings
from django.db import transaction
from django.utils.decorators import method_decorator
from django_filters import rest_framework as filters
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers as drf_serializers

from . import services
from .cookies import clear_refresh_cookie, set_refresh_cookie
from .models import Role, User
from .permissions import CanManageUsers, HasXRequestedWith
from .policies import can_manage
from .serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    MeUpdateSerializer,
    UserCreateSerializer,
    UserSerializer,
    UserUpdateSerializer,
)


_SESSION_SCHEMA = inline_serializer(
    "Session", {"access": drf_serializers.CharField(), "user": UserSerializer()}
)


def _session_response(user, refresh, status_code=status.HTTP_200_OK):
    """Access token in the body (kept in memory by the SPA), refresh token in an httpOnly cookie."""
    response = Response(
        {"access": str(refresh.access_token), "user": UserSerializer(user).data},
        status=status_code,
    )
    set_refresh_cookie(response, str(refresh))
    response["Cache-Control"] = "no-store"
    return response


# ======================================================================= auth
class _PublicAuthView(APIView):
    """Auth endpoints that do not take a Bearer token. Overriding the header
    keeps their failures as proper 401s (DRF would otherwise turn them into 403)."""

    authentication_classes: list = []
    throttle_classes = [ScopedRateThrottle]

    def get_authenticate_header(self, request):
        return "Bearer"


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class LoginView(_PublicAuthView):
    permission_classes = [AllowAny]
    throttle_scope = "login"

    @extend_schema(request=LoginSerializer, responses=_SESSION_SCHEMA)
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = services.login(request=request, **serializer.validated_data)
        return _session_response(user, services.issue_refresh_token(user))


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class RefreshView(_PublicAuthView):
    permission_classes = [HasXRequestedWith]
    throttle_scope = "refresh"

    @extend_schema(request=None, responses=_SESSION_SCHEMA)
    def post(self, request):
        raw = request.COOKIES.get(settings.REFRESH_COOKIE_NAME)
        if not raw:
            raise NotAuthenticated("No active session.")
        user, refresh = services.rotate_refresh_token(raw, request)
        return _session_response(user, refresh)

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if response.status_code == status.HTTP_401_UNAUTHORIZED:
            clear_refresh_cookie(response)  # a dead cookie is useless, drop it
        return response


class LogoutView(_PublicAuthView):
    permission_classes = [HasXRequestedWith]
    throttle_scope = "refresh"

    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        raw = request.COOKIES.get(settings.REFRESH_COOKIE_NAME)
        if raw:
            services.blacklist_quietly(raw)
        response = Response(status=status.HTTP_204_NO_CONTENT)
        clear_refresh_cookie(response)
        return response


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=UserSerializer)
    def get(self, request):
        return Response(UserSerializer(request.user).data)

    @extend_schema(request=MeUpdateSerializer, responses=UserSerializer)
    def patch(self, request):
        serializer = MeUpdateSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(UserSerializer(request.user).data)


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password"

    @extend_schema(request=ChangePasswordSerializer, responses=_SESSION_SCHEMA)
    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        services.change_password(request.user, serializer.validated_data["new_password"])
        # All old sessions are revoked; give THIS device a fresh one.
        return _session_response(request.user, services.issue_refresh_token(request.user))


# ======================================================================= users
class UserFilter(filters.FilterSet):
    role = filters.ChoiceFilter(choices=Role.choices)
    branch = filters.UUIDFilter(field_name="branch_id")
    is_deactivated = filters.BooleanFilter()

    class Meta:
        model = User
        fields = ["role", "branch", "is_deactivated"]


class UserViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """
    Users are never deleted, only deactivated. Visibility:
      * Company Admin / super user: everyone (filter with ?branch=)
      * Branch Head: only users of his own branch
      * Employee: no access (403)
    Anything outside the caller's scope returns 404.
    """

    permission_classes = [IsAuthenticated, CanManageUsers]
    filterset_class = UserFilter
    search_fields = ["name", "email"]
    ordering_fields = ["name", "email", "role", "created_at"]
    ordering = ["-created_at"]
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # API docs generation
            return User.objects.none()
        return User.objects.with_branch().for_user(self.request.user)

    def get_serializer_class(self):
        if self.action == "create":
            return UserCreateSerializer
        if self.action == "partial_update":
            return UserUpdateSerializer
        return UserSerializer

    def perform_create(self, serializer):
        serializer.instance = services.create_user(
            actor=self.request.user, validated_data=dict(serializer.validated_data)
        )

    def _managed_object(self):
        target = self.get_object()  # 404 when outside the caller's scope
        if not can_manage(self.request.user, target):
            raise PermissionDenied("You are not allowed to change this user.")
        return target

    @extend_schema(request=None, responses=UserSerializer)
    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        target = self._managed_object()
        services.set_deactivated(actor=request.user, target=target, deactivated=True)
        return Response(UserSerializer(target).data)

    @extend_schema(request=None, responses=UserSerializer)
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        target = self._managed_object()
        services.set_deactivated(actor=request.user, target=target, deactivated=False)
        return Response(UserSerializer(target).data)
