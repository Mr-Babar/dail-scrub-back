"""TCPA usage numbers for the API usage page (same shape as BLA's)."""
import datetime as dt

from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.bla.services import resolve_scope

from .models import CallKind


def usage(user, params) -> dict:
    try:
        days = max(1, min(int(params.get("days") or 30), 90))
    except (TypeError, ValueError):
        raise ValidationError({"days": ["Use a number of days (1-90)."]}) from None
    scope = resolve_scope(user, params.get("branch"))
    since = timezone.now() - dt.timedelta(days=days)
    sql = (
        "SELECT (created_at AT TIME ZONE 'UTC')::date AS day, "
        "count(*) FILTER (WHERE kind <> %s), COALESCE(sum(numbers_sent), 0), "
        "count(*) FILTER (WHERE NOT success AND kind <> %s), "
        "COALESCE(avg(duration_ms) FILTER (WHERE kind <> %s), 0)::int "
        "FROM tcpa_tcpaapicall WHERE created_at >= %s"
    )
    # "result" polls of queued jobs are free: not counted as calls (their failures neither)
    args = [CallKind.RESULT, CallKind.RESULT, CallKind.RESULT, since]
    if scope:
        sql += " AND branch_id = %s"
        args.append(scope)
    sql += " GROUP BY 1 ORDER BY 1"
    with connection.cursor() as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    per_day = [
        {"day": day.isoformat(), "calls": calls, "numbers_sent": int(sent), "failed_calls": failed,
         "avg_duration_ms": avg}
        for day, calls, sent, failed, avg in rows
    ]
    return {
        "days": days,
        "totals": {
            "calls": sum(d["calls"] for d in per_day),
            "numbers_sent": sum(d["numbers_sent"] for d in per_day),
            "failed_calls": sum(d["failed_calls"] for d in per_day),
        },
        "per_day": per_day,
    }
