from django_filters import rest_framework as filters
from rest_framework import mixins, viewsets

from .models import AuditAction, AuditLog
from .serializers import AuditLogSerializer


class AuditLogFilter(filters.FilterSet):
    branch = filters.UUIDFilter(field_name="branch_id")
    actor = filters.UUIDFilter(field_name="actor_id")
    action = filters.ChoiceFilter(choices=AuditAction.choices)
    target_type = filters.CharFilter()
    target_id = filters.CharFilter()
    date_from = filters.DateFilter(field_name="created_at", lookup_expr="date__gte")
    date_to = filters.DateFilter(field_name="created_at", lookup_expr="date__lte")

    class Meta:
        model = AuditLog
        fields = ["branch", "actor", "action", "target_type", "target_id"]


class AuditLogViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Read-only audit trail.
    Company Admin: everything. Anyone else given `audit.view`: only rows of their branch.
    """

    serializer_class = AuditLogSerializer
    filterset_class = AuditLogFilter
    search_fields: list = []
    ordering_fields = ["created_at"]
    ordering = ["-created_at"]
    required_permissions = {"list": "audit.view"}

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AuditLog.objects.none()
        user = self.request.user
        qs = AuditLog.objects.select_related("branch")
        if user.can_access_all_branches:
            return qs
        return qs.filter(branch_id=user.branch_id)
