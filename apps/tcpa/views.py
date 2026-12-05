import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, NotFound, ParseError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import services
from .models import RemoteState, TcpaRemoteJob

security = logging.getLogger("security")
log = logging.getLogger(__name__)


class BadSignature(APIException):
    # Not AuthenticationFailed: DRF turns that into 403 when the view has no authenticators.
    status_code = status.HTTP_401_UNAUTHORIZED
    default_code = "bad_signature"
    default_detail = "Bad signature."


class TcpaWebhookView(APIView):
    """TCPA calls this when a queued (big-list) job is finished (plan 04, section 4.3).

    Public URL, protected by TCPA's signature: header `X-Webhook-Signature: sha256=<hex>`, the
    HMAC-SHA256 of the RAW body with TCPA_WEBHOOK_SECRET (from TCPA's API keys page).
    Body: {"job_key": "...", "status": "result_ready" | "error"}  (test button: status "test").

    It only marks the job; the waiting worker then fetches the result with the job_key. Answers
    fast (TCPA retries after 1, 5 and 30 minutes on a non-2xx answer).
    """

    permission_classes = [AllowAny]
    authentication_classes: list = []
    parser_classes: list = []  # the RAW body is needed for the signature
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "tcpa_webhook"

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT, 401: OpenApiTypes.OBJECT})
    def post(self, request):
        secret = settings.TCPA_WEBHOOK_SECRET
        if not secret:
            raise NotFound("Webhook is not set up.")
        raw = request.body
        expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        given = request.headers.get("X-Webhook-Signature", "").strip().lower()
        # bytes: compare_digest refuses non-ASCII text (a junk header must be a 401, not a 500)
        if not hmac.compare_digest(expected.encode(), given.encode("utf-8", "replace")):
            security.warning("tcpa_webhook_bad_signature ip=%s", request.META.get("REMOTE_ADDR", ""))
            raise BadSignature()
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ParseError("Body is not JSON.") from None
        if not isinstance(data, dict):
            raise ParseError("Body must be a JSON object.")
        job_key = str(data.get("job_key") or "")[:64]
        state = str(data.get("status") or "").strip().lower()
        if state == "test":
            log.info("tcpa webhook test received")
            return Response({"ok": True, "test": True})
        if state == "result_ready":
            changes = {"state": RemoteState.READY, "error": ""}
        elif state in ("error", "failed"):
            changes = {"state": RemoteState.FAILED, "error": f"TCPA webhook status: {state}"}
        else:
            log.warning("tcpa webhook unknown status key=%s status=%s", job_key, state[:30])
            return Response({"ok": True})
        updated = TcpaRemoteJob.objects.filter(job_key=job_key, state=RemoteState.QUEUED).update(
            webhook_at=timezone.now(), **changes
        )
        log.info("tcpa webhook key=%s status=%s matched=%s", job_key, state, bool(updated))
        # Unknown / already handled keys also get 200: nothing to retry, nothing revealed.
        return Response({"ok": True})


class TcpaUsageView(APIView):
    """TCPA Litigator usage (paid requests), like the BLA usage page."""

    required_permissions = {"get": "bla.usage.view"}

    @extend_schema(
        parameters=[OpenApiParameter("branch", OpenApiTypes.UUID), OpenApiParameter("days", int)],
        responses=inline_serializer("TcpaUsage", {
            "days": serializers.IntegerField(), "totals": serializers.DictField(),
            "per_day": serializers.ListField(child=serializers.DictField()),
        }),
    )
    def get(self, request):
        return Response(services.usage(request.user, request.query_params))
