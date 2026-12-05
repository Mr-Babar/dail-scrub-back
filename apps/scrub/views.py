from django.db import transaction
from django.http import HttpResponseBase, StreamingHttpResponse
from django.utils.decorators import method_decorator
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.rbac import services as rbac
from apps.rbac.drf import AUTHENTICATED

from . import downloads, registry, services
from .exceptions import DownloadLinkExpired
from .models import JobStatus, JobType, ScrubJob
from .serializers import (
    DownloadLinkResponse, DownloadLinkSerializer, ScrubFileSerializer, ScrubJobSerializer,
    SingleSerializer, StartJobSerializer, UploadSerializer,
)


class FeatureListView(APIView):
    """The scrub checkboxes: every feature, whether it is built and whether this user has it."""

    required_permissions = {"get": AUTHENTICATED}

    @extend_schema(responses=inline_serializer("ScrubFeature", {
        "code": serializers.CharField(), "label": serializers.CharField(),
        "available": serializers.BooleanField(), "allowed": serializers.BooleanField(),
    }, many=True))
    def get(self, request):
        perms = rbac.effective_permissions(request.user)
        return Response([
            {"code": f.code, "label": f.label, "available": f.available, "allowed": f.permission in perms}
            for f in registry.FEATURES.values()
        ])


class FileUploadView(APIView):
    parser_classes = [MultiPartParser]
    required_permissions = {"post": AUTHENTICATED}  # needs any scrub feature (checked in service)
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "scrub_upload"

    @extend_schema(request=UploadSerializer, responses={201: ScrubFileSerializer})
    def post(self, request):
        body = UploadSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        scrub_file = services.upload_file(
            actor=request.user, uploaded=body.validated_data["file"],
            branch_id=body.validated_data.get("branch"),
        )
        return Response(ScrubFileSerializer(scrub_file).data, status=status.HTTP_201_CREATED)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class SingleCheckView(APIView):
    """Check one number now. Not atomic: a paid API call must never hold a DB transaction."""

    required_permissions = {"post": AUTHENTICATED}  # needs the ticked features (checked in service)
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "scrub_single"

    @extend_schema(request=SingleSerializer, responses=inline_serializer("SingleResult", {
        "job": ScrubJobSerializer(), "result": serializers.DictField(),
    }))
    def post(self, request):
        body = SingleSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        out = services.run_single(
            actor=request.user, raw_phone=body.validated_data["phone"],
            features=body.validated_data["features"], branch_id=body.validated_data.get("branch"),
            contact_name=body.validated_data.get("contact_name", ""),
        )
        job = ScrubJob.objects.select_related("branch", "created_by", "file").get(pk=out["job"].pk)
        context = {"request": request}
        return Response({"job": ScrubJobSerializer(job, context=context).data, "result": out["result"]})


class JobFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=JobStatus.choices)
    type = filters.ChoiceFilter(choices=JobType.choices)
    created_by = filters.UUIDFilter(field_name="created_by_id")

    class Meta:
        model = ScrubJob
        fields = ["status", "type", "created_by"]


class ScrubJobViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = ScrubJob.objects.select_related("branch", "created_by", "file")
    serializer_class = ScrubJobSerializer
    # Who sees which jobs is decided in services.visible_jobs (own jobs for anyone who can
    # scrub, the whole branch with scrub.jobs.view); it raises 403 for everyone else.
    required_permissions = {
        "list": AUTHENTICATED,
        "retrieve": AUTHENTICATED,
        "create": AUTHENTICATED,  # needs the ticked features (checked in service)
        "cancel": AUTHENTICATED,  # + owner / Branch Head / Company Admin (service)
        "download_link": "scrub.jobs.download",
    }
    filterset_class = JobFilter
    ordering_fields = ["created_at"]
    ordering = ["-created_at"]
    search_fields: list = []
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ScrubJob.objects.none()
        queryset = services.visible_jobs(self.request.user, self.queryset)
        branch_id = self.request.query_params.get("branch")
        if branch_id and self.request.user.can_access_all_branches:
            queryset = queryset.filter(branch_id=branch_id)
        return queryset

    @extend_schema(request=StartJobSerializer, responses={202: ScrubJobSerializer})
    def create(self, request):
        body = StartJobSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        scrub_file = services.visible_files(request.user).select_related("branch").filter(
            pk=body.validated_data["file"]
        ).first()
        if scrub_file is None:
            raise NotFound()
        job = services.start_file_job(
            actor=request.user, file=scrub_file, phone_column=body.validated_data["phone_column"],
            features=body.validated_data["features"], request=request,
        )
        job = self.get_queryset().get(pk=job.pk)
        return Response(self.get_serializer(job).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(request=None, responses=ScrubJobSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        job = services.cancel_job(actor=request.user, job=self.get_object(), request=request)
        return Response(self.get_serializer(self.get_queryset().get(pk=job.pk)).data)

    @extend_schema(request=DownloadLinkSerializer, responses=DownloadLinkResponse)
    @action(detail=True, methods=["post"], url_path="download-link")
    def download_link(self, request, pk=None):
        body = DownloadLinkSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        link = services.create_job_download_link(
            actor=request.user, job=self.get_object(), file_type=body.validated_data["type"],
            request=request,
        )
        return Response(link)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class DownloadView(APIView):
    """Opens a one-time download link. Public URL: the random token IS the permission,
    and the owner's access is checked again before anything is sent."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "scrub_download"

    @extend_schema(responses={(200, "text/csv"): bytes})
    def get(self, request, token):
        payload = downloads.consume(token)
        user = User.objects.select_related("branch").filter(pk=payload["user_id"]).first()
        if user is None or not user.is_active or (user.branch_id and not user.branch.is_active):
            raise DownloadLinkExpired()
        result = downloads.handler_for(payload["kind"])(user, payload["params"])
        if isinstance(result, HttpResponseBase):  # e.g. a ready file (Data Bank export)
            return result
        filename, chunks = result
        response = StreamingHttpResponse(chunks, content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
