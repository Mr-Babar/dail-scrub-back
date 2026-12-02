from django.conf import settings
from django.db import transaction
from django.utils.decorators import method_decorator
from django_filters import rest_framework as filters
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers as drf_serializers
from rest_framework.exceptions import MethodNotAllowed, NotAuthenticated, PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.rbac import services as rbac
from apps.rbac.drf import AUTHENTICATED
from apps.rbac.serializers import UserRolesStateSerializer, UserRolesUpdateSerializer

from . import services
from .cookies import clear_refresh_cookie, set_refresh_cookie
from .models import Position, User
from .permissions import HasXRequestedWith
from .policies import can_manage
from .serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    ManagedUserSerializer,
    MeSerializer,
    MeUpdateSerializer,
    UserCreateSerializer,
    UserUpdateSerializer,
)


_SESSION_SCHEMA = inline_serializer(
    "Session", {"access": drf_serializers.CharField(), "user": MeSerializer()}
)


def _session_response(user, refresh, status_code=status.HTTP_200_OK):
    """Access token in the body (kept in memory by the SPA), refresh token in an httpOnly cookie."""
    response = Response(
        {"access": str(refresh.access_token), "user": MeSerializer(user).data},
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
    required_permissions = {"get": AUTHENTICATED, "patch": AUTHENTICATED}

    @extend_schema(responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(request.user).data)

    @extend_schema(request=MeUpdateSerializer, responses=MeSerializer)
    def patch(self, request):
        serializer = MeUpdateSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        services.update_user(
            actor=request.user,
            target=request.user,
            validated_data=dict(serializer.validated_data),
            request=request,
        )
        return Response(MeSerializer(request.user).data)


class ChangePasswordView(APIView):
    required_permissions = {"post": AUTHENTICATED}
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password"

    @extend_schema(request=ChangePasswordSerializer, responses=_SESSION_SCHEMA)
    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        services.change_password(
            request.user, serializer.validated_data["new_password"], request=request
        )
        # All old sessions are revoked; give THIS device a fresh one.
        return _session_response(request.user, services.issue_refresh_token(request.user))


# ======================================================================= users
class UserFilter(filters.FilterSet):
    position = filters.ChoiceFilter(choices=Position.choices)
    branch = filters.UUIDFilter(field_name="branch_id")
    is_deactivated = filters.BooleanFilter()

    class Meta:
        model = User
        fields = ["position", "branch", "is_deactivated"]


class UserViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """
    Users are never deleted, only deactivated.
    Three checks on every request:
      1. permission code (required_permissions, checked by RBACPermission)
      2. branch scope    (get_queryset: outside your branch = 404)
      3. hierarchy       (can_manage: only people below you can be changed)
    """

    required_permissions = {
        "list": "users.view",
        "retrieve": "users.view",
        "create": "users.create",
        "partial_update": "users.update",
        "update": "users.update",  # full PUT is refused with 405 in update()
        "deactivate": "users.deactivate",
        "activate": "users.deactivate",
        "user_roles": "roles.assign",
    }
    filterset_class = UserFilter
    search_fields = ["name", "email"]
    ordering_fields = ["name", "email", "position", "created_at"]
    ordering = ["-created_at"]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # API docs generation
            return User.objects.none()
        return (
            User.objects.with_branch()
            .prefetch_related(rbac.prefetch_user_roles())  # role chips: one query for the page
            .for_user(self.request.user)
        )

    def get_serializer_class(self):
        if self.action == "create":
            return UserCreateSerializer
        if self.action == "partial_update":
            return UserUpdateSerializer
        return ManagedUserSerializer

    def update(self, request, *args, **kwargs):
        if not kwargs.get("partial"):
            raise MethodNotAllowed("PUT")  # PUT only exists on /users/{id}/roles/
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.instance = services.create_user(
            actor=self.request.user,
            validated_data=dict(serializer.validated_data),
            request=self.request,
        )

    def perform_update(self, serializer):
        serializer.instance = services.update_user(
            actor=self.request.user,
            target=serializer.instance,
            validated_data=dict(serializer.validated_data),
            request=self.request,
        )

    def _managed_object(self):
        target = self.get_object()  # 404 when outside the caller's scope
        if not can_manage(self.request.user, target):
            raise PermissionDenied("You are not allowed to change this user.")
        return target

    def _row(self, user):
        return ManagedUserSerializer(user, context=self.get_serializer_context()).data

    @extend_schema(request=None, responses=ManagedUserSerializer)
    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        target = self._managed_object()
        services.set_deactivated(actor=request.user, target=target, deactivated=True, request=request)
        return Response(self._row(target))

    @extend_schema(request=None, responses=ManagedUserSerializer)
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        target = self._managed_object()
        services.set_deactivated(actor=request.user, target=target, deactivated=False, request=request)
        return Response(self._row(target))

    def _roles_state(self, state):
        return UserRolesStateSerializer(state, context=self.get_serializer_context()).data

    @extend_schema(methods=["GET"], request=None, responses=UserRolesStateSerializer)
    @extend_schema(methods=["PUT"], request=UserRolesUpdateSerializer, responses=UserRolesStateSerializer)
    @action(detail=True, methods=["get", "put"], url_path="roles")
    def user_roles(self, request, pk=None):
        """A user's roles. PUT replaces them (full list of role ids)."""
        target = self._managed_object()
        if request.method == "GET":
            return Response(self._roles_state(rbac.user_roles_state(request.user, target)))
        serializer = UserRolesUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        state = rbac.set_user_roles(
            actor=request.user,
            target=target,
            role_ids=serializer.validated_data["roles"],
            request=request,
        )
        return Response(self._roles_state(state))
