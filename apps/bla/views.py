from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services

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


class BankDownloadLinkView(APIView):
    required_permissions = {"post": "bla.bank.download"}

    @extend_schema(
        request=inline_serializer("BankDownloadRequest", {
            "branch": serializers.UUIDField(required=False, allow_null=True),
            "status": serializers.ChoiceField(choices=["clean", "flagged"], required=False, allow_null=True),
            "area_codes": serializers.ListField(child=serializers.CharField(), required=False),
        }),
        responses=inline_serializer("BankDownloadLink", {
            "url": serializers.CharField(), "expires_in": serializers.IntegerField(),
        }),
    )
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return Response(services.create_bank_download_link(actor=request.user, data=data, request=request))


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
