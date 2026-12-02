"""One consistent error format for the whole API:

    {"error": {"code": "...", "message": "...", "details": {...}}}
"""
from django.core.exceptions import PermissionDenied
from django.db import DEFAULT_DB_ALIAS
from django.http import Http404
from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.views import set_rollback


def _message(detail):
    if isinstance(detail, dict):
        return "Validation failed."
    if isinstance(detail, list):
        return str(detail[0]) if detail else "Validation failed."
    return str(detail)


def _is_non_atomic(view) -> bool:
    dispatch = getattr(view, "dispatch", None)
    return DEFAULT_DB_ALIAS in getattr(dispatch, "_non_atomic_requests", set())


def api_exception_handler(exc, context):
    if isinstance(exc, Http404):
        exc = exceptions.NotFound()
    elif isinstance(exc, PermissionDenied):
        exc = exceptions.PermissionDenied()

    if not isinstance(exc, exceptions.APIException):
        return None  # real server error: Django logs it and returns 500

    if isinstance(exc, exceptions.ValidationError):
        code, details = "validation_error", exc.detail
        if isinstance(details, list):
            details = {"non_field_errors": details}
    elif isinstance(exc, exceptions.Throttled):
        code, details = "throttled", {}
    else:
        codes = exc.get_codes()
        code = codes if isinstance(codes, str) else "error"
        details = getattr(exc, "extra_details", {})

    headers = {}
    if getattr(exc, "auth_header", None):
        headers["WWW-Authenticate"] = exc.auth_header
    if getattr(exc, "wait", None):
        headers["Retry-After"] = str(int(exc.wait))

    # Roll back the request transaction - except for views that are deliberately
    # non-atomic (login / refresh), whose security writes must survive a 401.
    if not _is_non_atomic(context.get("view")):
        set_rollback()

    return Response(
        {"error": {"code": code, "message": _message(exc.detail), "details": details}},
        status=exc.status_code,
        headers=headers,
    )
