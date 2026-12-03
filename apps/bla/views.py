import datetime as dt

from django.conf import settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from . import exports, services
from .models import BankStatus, BlaExport, ExportState

_BRANCH = OpenApiParameter("branch", OpenApiTypes.UUID, description="Company Admin only: one branch")
_STATUS = OpenApiParameter("status", str, enum=["clean", "flagged"])
_AREA = OpenApiParameter("area_code", str, description="3 digits")


class BankListView(APIView):
    """Data Bank: numbers your branch checked, latest status. Cursor pagination (`after`)."""

    required_permissions = {"get": "bla.bank.view"}

    @extend_schema(
        parameters=[
            _BRANCH, _STATUS, _AREA,
            OpenApiParameter("search", str, description="Number or its first digits"),
            OpenApiParameter("after", str, description="`next_after` of the previous page"),
            OpenApiParameter("limit", int, description="1-100, default 50"),
        ],
        responses=inline_serializer("BankPage", {
            "results": serializers.ListField(child=serializers.DictField()),
            "next_after": serializers.CharField(allow_null=True),
        }),
    )
    def get(self, request):
        return Response(services.bank_page(request.user, request.query_params))


class BankSummaryView(APIView):
    required_permissions = {"get": "bla.bank.view"}

    @extend_schema(parameters=[_BRANCH, _AREA], responses=inline_serializer("BankSummary", {
        "total": serializers.IntegerField(), "clean": serializers.IntegerField(),
        "flagged": serializers.IntegerField(),
    }))
    def get(self, request):
        return Response(services.bank_summary(request.user, request.query_params))


class AreaCodeListView(APIView):
    required_permissions = {"get": "bla.bank.view"}

    @extend_schema(parameters=[_BRANCH], responses=inline_serializer("BankAreaCode", {
        "area_code": serializers.CharField(), "total": serializers.IntegerField(),
        "clean": serializers.IntegerField(), "flagged": serializers.IntegerField(),
    }, many=True))
    def get(self, request):
        return Response(services.area_codes(request.user, request.query_params))


class ExportSerializer(serializers.ModelSerializer):
    branch = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    area_codes = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()
    expires_at = serializers.SerializerMethodField()

    class Meta:
        model = BlaExport
        fields = [
            "id", "state", "branch", "status", "area_codes", "total_rows", "written_rows", "progress",
            "size_bytes", "error_message", "created_at", "finished_at", "expires_at",
        ]
        read_only_fields = fields

    def get_branch(self, obj):
        return {"id": str(obj.branch_id), "name": obj.branch.name} if obj.branch_id else None

    def get_status(self, obj):
        return BankStatus(obj.status_filter).label if obj.status_filter else None

    def get_area_codes(self, obj):
        return [f"{a:03d}" for a in obj.area_codes]

    def get_progress(self, obj):
        if obj.state == ExportState.COMPLETED:
            return 100
        if not obj.total_rows:
            return 0
        return min(99, int(obj.written_rows * 100 / obj.total_rows))

    def get_expires_at(self, obj):
        if obj.state != ExportState.COMPLETED or not obj.finished_at:
            return None
        return obj.finished_at + dt.timedelta(days=settings.SCRUB_FILE_KEEP_DAYS)


class ExportViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Data Bank CSV built in the background. Your own exports only."""

    serializer_class = ExportSerializer
    required_permissions = {
        "list": "bla.bank.download",
        "retrieve": "bla.bank.download",
        "create": "bla.bank.download",
        "download_link": "bla.bank.download",
    }
    ordering = ["-created_at"]
    filter_backends: list = []
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return BlaExport.objects.none()
        return exports.visible_exports(self.request.user).order_by("-created_at")

    @extend_schema(
        request=inline_serializer("ExportRequest", {
            "branch": serializers.UUIDField(required=False, allow_null=True),
            "status": serializers.ChoiceField(choices=["clean", "flagged"], required=False, allow_null=True),
            "area_codes": serializers.ListField(child=serializers.CharField(), required=False),
        }),
        responses={202: ExportSerializer},
    )
    def create(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        export = exports.create_export(actor=request.user, data=data, request=request)
        export = self.get_queryset().get(pk=export.pk)
        return Response(self.get_serializer(export).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(request=None, responses=inline_serializer("ExportDownloadLink", {
        "url": serializers.CharField(), "expires_in": serializers.IntegerField(),
    }))
    @action(detail=True, methods=["post"], url_path="download-link")
    def download_link(self, request, pk=None):
        return Response(exports.create_download_link(actor=request.user, export=self.get_object()))


class UsageView(APIView):
    """API cost numbers (plan 03, decision 5): only with `bla.usage.view`."""

    required_permissions = {"get": "bla.usage.view"}

    @extend_schema(
        parameters=[_BRANCH, OpenApiParameter("days", int, description="1-90, default 30")],
        responses=inline_serializer("BlaUsage", {
            "days": serializers.IntegerField(), "totals": serializers.DictField(),
            "per_day": serializers.ListField(child=serializers.DictField()),
        }),
    )
    def get(self, request):
        return Response(services.usage(request.user, request.query_params))
