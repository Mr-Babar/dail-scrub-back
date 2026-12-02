from django_filters import rest_framework as filters
from rest_framework import mixins, viewsets

from . import services
from .models import Branch
from .serializers import BranchSerializer


class BranchFilter(filters.FilterSet):
    class Meta:
        model = Branch
        fields = ["is_active"]


class BranchViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """No DELETE on purpose: branches are switched off with `is_active=false`."""

    serializer_class = BranchSerializer
    required_permissions = {
        "list": "branches.view",
        "retrieve": "branches.view",
        "create": "branches.manage",
        "partial_update": "branches.manage",
    }
    filterset_class = BranchFilter
    search_fields = ["name", "address"]
    ordering_fields = ["name", "created_at"]
    ordering = ["name"]
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # API docs generation
            return Branch.objects.none()
        return Branch.objects.for_user(self.request.user)

    def perform_create(self, serializer):
        serializer.instance = services.create_branch(
            actor=self.request.user,
            validated_data=dict(serializer.validated_data),
            request=self.request,
        )

    def perform_update(self, serializer):
        serializer.instance = services.update_branch(
            actor=self.request.user,
            branch=serializer.instance,
            validated_data=dict(serializer.validated_data),
            request=self.request,
        )
