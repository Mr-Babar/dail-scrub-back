from django.db.models import Q
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Position, User

from . import services
from .drf import AUTHENTICATED
from .models import Permission, Role
from .serializers import (
    PermissionSerializer,
    RoleCreateSerializer,
    RoleSerializer,
    RoleUpdateSerializer,
)


class PermissionCatalogView(APIView):
    """The permission catalog. Small and fixed, so not paginated."""

    required_permissions = {"get": AUTHENTICATED}

    @extend_schema(responses=PermissionSerializer(many=True))
    def get(self, request):
        perms = Permission.objects.filter(is_active=True)
        return Response(PermissionSerializer(perms, many=True).data)


class RoleFilter(filters.FilterSet):
    scope = filters.ChoiceFilter(
        choices=[("company", "Company"), ("branch", "Branch")], method="filter_scope"
    )
    branch = filters.UUIDFilter(field_name="branch_id")
    position = filters.ChoiceFilter(choices=[(Position.BRANCH_HEAD, "Branch Head"),
                                             (Position.EMPLOYEE, "Employee")])
    assignable_to = filters.UUIDFilter(method="filter_assignable_to")

    class Meta:
        model = Role
        fields = ["scope", "branch", "position", "assignable_to"]

    def filter_scope(self, queryset, name, value):
        return queryset.filter(branch__isnull=(value == "company"))

    def filter_assignable_to(self, queryset, name, value):
        """Only roles that FIT that user (the user must be visible to the caller)."""
        target = User.objects.for_user(self.request.user).filter(pk=value).first()
        if target is None:
            return queryset.none()
        return queryset.filter(position=target.position).filter(
            Q(branch__isnull=True) | Q(branch_id=target.branch_id)
        )


class RoleViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Company roles + branch roles.
      * Company Admin: every role.
      * Branch Head: company roles + his own branch's roles (others are 404).
    Writes go through rbac.services (scope, ceiling, audit).
    """

    serializer_class = RoleSerializer
    required_permissions = {
        "list": "roles.view",
        "retrieve": "roles.view",
        "create": "roles.manage",
        "partial_update": "roles.manage",
        "update": "roles.manage",  # full PUT is refused with 405 in update()
        "destroy": "roles.manage",
    }
    filterset_class = RoleFilter
    search_fields = ["name", "description"]
    ordering_fields = ["name", "created_at"]
    ordering = ["name"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Role.objects.none()
        return services.roles_with_details(Role.objects.for_user(self.request.user))

    def _read(self, role, status_code=status.HTTP_200_OK):
        fresh = services.roles_with_details(Role.objects.filter(pk=role.pk)).get()
        return Response(RoleSerializer(fresh, context=self.get_serializer_context()).data, status=status_code)

    @extend_schema(request=RoleCreateSerializer, responses={201: RoleSerializer})
    def create(self, request, *args, **kwargs):
        serializer = RoleCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        role = services.create_role(actor=request.user, data=serializer.validated_data, request=request)
        return self._read(role, status.HTTP_201_CREATED)

    @extend_schema(request=RoleUpdateSerializer, responses=RoleSerializer)
    def partial_update(self, request, *args, **kwargs):
        role = self.get_object()  # 404 outside the caller's scope
        serializer = RoleUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        role = services.update_role(actor=request.user, role=role, data=serializer.validated_data, request=request)
        return self._read(role)

    def update(self, request, *args, **kwargs):
        if not kwargs.get("partial"):
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        role = self.get_object()
        services.delete_role(actor=request.user, role=role, request=request)
        return Response(status=status.HTTP_204_NO_CONTENT)
