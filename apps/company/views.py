from django.http import FileResponse, Http404, HttpResponseNotModified
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import SINGLETON_ID, CompanySettings


class PublicConfigView(APIView):
    """Public app settings the login page needs BEFORE anyone logs in.
    Only display values (never secrets): company name, logo, favicon, main color.
    ETag: browsers ask "changed?" and get a tiny 304 when nothing changed."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=inline_serializer("PublicConfig", {
        "company_name": serializers.CharField(), "primary_color": serializers.CharField(),
        "logo_url": serializers.CharField(allow_null=True), "favicon_url": serializers.CharField(allow_null=True),
        "version": serializers.CharField(),
    }))
    def get(self, request):
        data = services.public_config()
        etag = f'"{data["version"]}"'
        if request.headers.get("If-None-Match") == etag:
            return HttpResponseNotModified(headers={"ETag": etag})
        return Response(data, headers={"ETag": etag, "Cache-Control": "no-cache"})


class BrandingAssetView(APIView):
    """The logo / favicon picture (public: shown on the login page). The URL carries the
    version (?v=...), so browsers may keep it for a year: a new upload gets a new URL."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    kind = "logo"

    @extend_schema(responses={(200, "image/png"): bytes})
    def get(self, request):
        row = CompanySettings.objects.filter(pk=SINGLETON_ID).first()
        field = getattr(row, self.kind, None) if row else None
        if not field:
            raise Http404()
        response = FileResponse(field.open("rb"), content_type="image/png")
        if request.query_params.get("v") == row.version:
            response["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response["Cache-Control"] = "no-cache"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'"
        return response


class LogoView(BrandingAssetView):
    kind = "logo"


class FaviconView(BrandingAssetView):
    kind = "favicon"


class CompanySettingsSerializer(serializers.ModelSerializer):
    logo_url = serializers.SerializerMethodField()
    favicon_url = serializers.SerializerMethodField()
    updated_by = serializers.SerializerMethodField()

    class Meta:
        model = CompanySettings
        fields = ["name", "primary_color", "logo_url", "favicon_url", "favicon_is_custom", "updated_at", "updated_by"]
        read_only_fields = fields

    def get_logo_url(self, row):
        return f"/api/v1/config/logo/?v={row.version}" if row.logo else None

    def get_favicon_url(self, row):
        return f"/api/v1/config/favicon/?v={row.version}" if row.favicon else None

    def get_updated_by(self, row):
        return {"id": str(row.updated_by_id), "name": row.updated_by.name} if row.updated_by_id else None


class CompanySettingsView(APIView):
    """Company Admin only: name, logo, favicon, main color. Every change is audited.
    PATCH as multipart (with images) or JSON: name, primary_color, logo, favicon,
    remove_logo, remove_favicon."""

    parser_classes = [MultiPartParser, JSONParser]
    required_permissions = {"get": "company.manage", "patch": "company.manage"}

    def _current(self):
        row = CompanySettings.objects.select_related("updated_by").filter(pk=SINGLETON_ID).first()
        if row is None:
            config = services.public_config()
            row = CompanySettings(name=config["company_name"], primary_color=config["primary_color"])
        return row

    @extend_schema(responses=CompanySettingsSerializer)
    def get(self, request):
        return Response(CompanySettingsSerializer(self._current()).data)

    @extend_schema(
        request={"multipart/form-data": inline_serializer("CompanySettingsUpdate", {
            "name": serializers.CharField(required=False),
            "primary_color": serializers.CharField(required=False),
            "logo": serializers.ImageField(required=False),
            "favicon": serializers.ImageField(required=False),
            "remove_logo": serializers.BooleanField(required=False),
            "remove_favicon": serializers.BooleanField(required=False),
        })},
        responses=CompanySettingsSerializer,
    )
    def patch(self, request):
        services.update_settings(actor=request.user, data=request.data, files=request.FILES, request=request)
        return Response(CompanySettingsSerializer(self._current()).data)
