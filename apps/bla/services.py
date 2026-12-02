"""
BLA read side: Data Bank list / counts / export, area codes, API usage (plan 03, 8 + 11.2).

Billion-scale rules used here (plan 03, 5A):
  * cursor pagination (`after` = last phone), never OFFSET
  * "starts with" search and area codes are NUMBER RANGES on the primary key
  * counts come from BlaBankCounter, never COUNT(*) on the big tables
"""
import datetime as dt
from collections.abc import Iterator

from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.audit import services as audit
from apps.audit.models import AuditAction
from apps.branches.models import Branch
from apps.rbac import services as rbac
from apps.scrub import downloads
from apps.scrub.phone import MAX_PHONE, area_range, prefix_range

from . import codes
from .models import COMPANY_SCOPE, BankStatus

MAX_PAGE = 100
EXPORT_CHUNK = 5000
MAX_AREA_CODES = 1000


# ======================================================================= scope
def resolve_scope(user, branch_id=None):
    """Branch id whose numbers to show, or None = whole company (Company Admin only)."""
    if user.can_access_all_branches:
        if not branch_id:
            return None
        if not Branch.objects.filter(pk=branch_id).exists():
            raise NotFound()
        return branch_id
    return user.branch_id


def _parse_status(value):
    if value in (None, ""):
        return None
    for s in BankStatus:
        if value == s.label:
            return int(s)
    raise ValidationError({"status": ["Use clean or flagged."]})


def _parse_area(value):
    if value in (None, ""):
        return None
    text = str(value).strip()
    if len(text) != 3 or not text.isdigit():
        raise ValidationError({"area_code": ["An area code is exactly 3 digits."]})
    return int(text)


def _phone_range(area_code, search) -> tuple[int, int] | None:
    low, high = 0, MAX_PHONE
    if area_code is not None:
        a_low, a_high = area_range(area_code)
        low, high = max(low, a_low), min(high, a_high)
    if search:
        digits = "".join(ch for ch in str(search) if ch.isdigit())
        if not digits:
            raise ValidationError({"search": ["Search with digits."]})
        try:
            s_low, s_high = prefix_range(digits[:10])
        except ValueError:
            raise ValidationError({"search": ["Search with 1 to 10 digits."]}) from None
        low, high = max(low, s_low), min(high, s_high)
    return (low, high) if low <= high else None


# ======================================================================= list
def _branch_page_sql(status_sql: str) -> str:
    """One page of a branch's numbers.

    The page is cut FIRST on the branch's own index (branch_id[, status], phone), then only
    those rows are looked up in the company Data Bank by primary key (LATERAL). A plain JOIN
    lets PostgreSQL walk the whole company Data Bank in phone order - fine at 10 rows,
    terrible at a billion. Args: branch_id, low, high, [status], limit.
    """
    return (
        "SELECT b.phone, b.status, d.reason_id, d.country_id, b.first_checked_at, b.last_checked_at "
        "FROM (SELECT phone, status, first_checked_at, last_checked_at FROM bla_branchnumber "
        f"      WHERE branch_id = %s AND phone BETWEEN %s AND %s{status_sql} "
        "      ORDER BY phone LIMIT %s) AS b "
        # LIMIT 1 keeps this a per-row primary-key lookup (PostgreSQL may not turn it into a join)
        "CROSS JOIN LATERAL (SELECT reason_id, country_id FROM bla_databank WHERE phone = b.phone LIMIT 1) AS d "
        "ORDER BY b.phone"
    )


def bank_page(user, params) -> dict:
    scope = resolve_scope(user, params.get("branch"))
    status = _parse_status(params.get("status"))
    area = _parse_area(params.get("area_code"))
    try:
        limit = max(1, min(int(params.get("limit") or 50), MAX_PAGE))
        after = int(params["after"]) if params.get("after") not in (None, "") else -1
    except (TypeError, ValueError):
        raise ValidationError({"after": ["Invalid cursor."]}) from None
    rng = _phone_range(area, params.get("search"))
    if rng is None:
        return {"results": [], "next_after": None}
    low, high = rng
    low = max(low, after + 1)

    if scope:
        status_sql = " AND status = %s" if status is not None else ""
        sql = _branch_page_sql(status_sql)
        args = [scope, low, high] + ([status] if status is not None else [])
    else:
        sql = (
            "SELECT d.phone, d.status, d.reason_id, d.country_id, d.first_checked_at, d.last_checked_at "
            "FROM bla_databank d WHERE d.phone BETWEEN %s AND %s"
        )
        args = [low, high]
        if status is not None:
            sql += " AND d.status = %s"
            args.append(status)
        sql += " ORDER BY d.phone LIMIT %s"
    args.append(limit + 1)
    with connection.cursor() as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "results": [
            {
                "phone": f"{p:010d}",
                "status": BankStatus(s).label,
                "reason": codes.code_for("reason", r),
                "country": codes.code_for("country", c),
                "first_checked_at": first,
                "last_checked_at": last,
            }
            for p, s, r, c, first, last in rows
        ],
        "next_after": str(rows[-1][0]) if more and rows else None,
    }


# ======================================================================= counts
def bank_summary(user, params) -> dict:
    scope = resolve_scope(user, params.get("branch")) or COMPANY_SCOPE
    area = _parse_area(params.get("area_code"))
    sql = "SELECT status, COALESCE(sum(total), 0) FROM bla_bankcounter WHERE scope_id = %s"
    args = [scope]
    if area is not None:
        sql += " AND area_code = %s"
        args.append(area)
    sql += " GROUP BY status"
    with connection.cursor() as cur:
        cur.execute(sql, args)
        by_status = {s: int(t) for s, t in cur.fetchall()}
    clean = by_status.get(BankStatus.CLEAN, 0)
    flagged = by_status.get(BankStatus.FLAGGED, 0)
    return {"total": clean + flagged, "clean": clean, "flagged": flagged}


def area_codes(user, params) -> list[dict]:
    scope = resolve_scope(user, params.get("branch")) or COMPANY_SCOPE
    with connection.cursor() as cur:
        cur.execute(
            "SELECT area_code, status, total FROM bla_bankcounter "
            "WHERE scope_id = %s AND total > 0 ORDER BY area_code",
            [scope],
        )
        rows = cur.fetchall()
    out: dict[int, dict] = {}
    for area, status, total in rows:
        item = out.setdefault(area, {"area_code": f"{area:03d}", "total": 0, "clean": 0, "flagged": 0})
        item[BankStatus(status).label] += int(total)
        item["total"] += int(total)
    return list(out.values())


# ======================================================================= export
def create_bank_download_link(*, actor, data: dict, request=None) -> dict:
    scope = resolve_scope(actor, data.get("branch"))
    status = _parse_status(data.get("status"))
    raw_codes = data.get("area_codes") or []
    if len(raw_codes) > MAX_AREA_CODES:
        raise ValidationError({"area_codes": [f"At most {MAX_AREA_CODES} area codes."]})
    areas = sorted({_parse_area(c) for c in raw_codes})
    audit.record(
        actor=actor, action=AuditAction.BLA_BANK_EXPORTED, target=actor,
        branch_id=scope, request=request,
        changes={"status": data.get("status") or "all", "area_codes": [f"{a:03d}" for a in areas][:50],
                 "scope": "company" if scope is None else "branch"},
    )
    params = {"branch": str(scope) if scope else None, "status": status, "areas": areas}
    return downloads.create_link(user=actor, kind="bla_bank", params=params)


def bank_download(user, params):
    """Runs when the one-time link is opened: access is checked again, right now."""
    rbac.require_permissions(user, ["bla.bank.download"])
    scope = params["branch"]
    if not user.can_access_all_branches:
        if scope is None or str(user.branch_id) != scope:
            raise NotFound()
    name = f"bla_data_bank_{timezone.localdate():%Y%m%d}.csv"
    header = ["phone", "status", "reason", "country", "first_checked_at", "last_checked_at"]
    return name, downloads.csv_chunks(header, _bank_rows(scope, params["status"], params["areas"]))


def _bank_rows(scope, status, areas) -> Iterator[list]:
    ranges = [area_range(a) for a in areas] if areas else [(0, MAX_PHONE)]
    for low, high in ranges:
        after = low - 1
        while True:
            status_sql = " AND status = %s" if status is not None else ""
            extra = [status] if status is not None else []
            if scope:
                sql = _branch_page_sql(status_sql)
                args = [scope, after + 1, high, *extra, EXPORT_CHUNK]
            else:
                sql = (
                    "SELECT phone, status, reason_id, country_id, first_checked_at, last_checked_at "
                    f"FROM bla_databank WHERE phone BETWEEN %s AND %s{status_sql} ORDER BY phone LIMIT %s"
                )
                args = [after + 1, high, *extra, EXPORT_CHUNK]
            with connection.cursor() as cur:
                cur.execute(sql, args)
                rows = cur.fetchall()
            if not rows:
                break
            for p, s, r, c, first, last in rows:
                yield [f"{p:010d}", BankStatus(s).label, codes.code_for("reason", r),
                       codes.code_for("country", c), first.isoformat(), last.isoformat()]
            after = rows[-1][0]


# ======================================================================= usage
def usage(user, params) -> dict:
    try:
        days = max(1, min(int(params.get("days") or 30), 90))
    except (TypeError, ValueError):
        raise ValidationError({"days": ["Use a number of days (1-90)."]}) from None
    scope = resolve_scope(user, params.get("branch"))
    since = timezone.now() - dt.timedelta(days=days)
    sql = (
        "SELECT (created_at AT TIME ZONE 'UTC')::date AS day, count(*), COALESCE(sum(numbers_sent), 0), "
        "count(*) FILTER (WHERE NOT success), COALESCE(avg(duration_ms), 0)::int "
        "FROM bla_blaapicall WHERE created_at >= %s"
    )
    args = [since]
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

