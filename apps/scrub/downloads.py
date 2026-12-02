"""
Downloads (plan 03, section 9).

1. An authenticated endpoint makes a ONE-TIME link: random token, stored in the cache for
   SCRUB_DOWNLOAD_LINK_SECONDS, bound to the user and to exactly what may be downloaded.
2. The browser opens the link (a normal download, no Authorization header needed).
   The token works once; the user's access is checked AGAIN at that moment.
3. The CSV is streamed in chunks read with keyset pagination: constant memory, any size.

Production: CACHE_URL must point to Redis so all web workers share the tokens.
"""
import csv
import io
import secrets
from collections.abc import Callable, Iterator

from django.conf import settings
from django.core.cache import cache
from django.db import connection

from . import registry
from .exceptions import DownloadLinkExpired
from .models import CheckStatus, FinalStatus, ScrubJob
from .phone import RejectReason

_PREFIX = "scrub:dl:"
CHUNK = 5000
_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")

JOB_FILE_TYPES = {
    "clean": [FinalStatus.CLEAN],
    "flagged": [FinalStatus.FLAGGED],
    "error": [FinalStatus.ERROR],
    "all": [FinalStatus.CLEAN, FinalStatus.FLAGGED, FinalStatus.ERROR],
    "invalid": None,
}

# kind -> handler(user, params) -> (filename, iterator of CSV text chunks)
_HANDLERS: dict[str, Callable] = {}


def register(kind: str, handler: Callable) -> None:
    _HANDLERS[kind] = handler


# ======================================================================= links
def create_link(*, user, kind: str, params: dict) -> dict:
    token = secrets.token_urlsafe(32)
    seconds = settings.SCRUB_DOWNLOAD_LINK_SECONDS
    cache.set(_PREFIX + token, {"user_id": str(user.pk), "kind": kind, "params": params}, timeout=seconds)
    return {"url": f"/api/v1/scrub/downloads/{token}/", "expires_in": seconds}


def consume(token: str) -> dict:
    key = _PREFIX + token
    payload = cache.get(key)
    # delete() returns True only for the first caller: the link really works once.
    if not payload or not cache.delete(key):
        raise DownloadLinkExpired()
    return payload


def handler_for(kind: str) -> Callable:
    if kind not in _HANDLERS:
        raise DownloadLinkExpired()
    return _HANDLERS[kind]


# ======================================================================= CSV helpers
def safe_cell(value):
    """CSV injection guard: Excel must never run a cell as a formula."""
    if isinstance(value, str) and value.startswith(_DANGEROUS):
        return "'" + value
    return "" if value is None else value


def csv_chunks(header: list[str], rows: Iterator[list]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    count = 0
    for row in rows:
        writer.writerow([safe_cell(v) for v in row])
        count += 1
        if count % 1000 == 0:
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)
    yield buffer.getvalue()


def status_label(value) -> str:
    return CheckStatus(value).label if value is not None else ""


# ======================================================================= job results
def job_file(job: ScrubJob, file_type: str) -> tuple[str, Iterator[str]]:
    name = f"scrub_{job.created_on:%Y%m%d}_{str(job.pk)[:8]}_{file_type}.csv"
    if file_type == "invalid":
        return name, csv_chunks(["row", "value", "reason"], _rejected_rows(job))
    feats = [registry.FEATURES[c] for c in job.features]
    header = ["phone", "final_status"]
    for f in feats:
        header += registry.checker_for(f.code).export_headers()
    return name, csv_chunks(header, _number_rows(job, feats, JOB_FILE_TYPES[file_type]))


def _number_rows(job, feats, statuses) -> Iterator[list]:
    cols = []
    for f in feats:
        cols += [f.status_column, *f.detail_columns]
    select = ", ".join(["row_number", "phone", "final_status", *cols])
    checkers = {f.code: registry.checker_for(f.code) for f in feats}
    for status in statuses:
        after = -1
        while True:
            with connection.cursor() as cur:
                # index (job_id, final_status, row_number): file order, no sort, no OFFSET
                cur.execute(
                    f"SELECT {select} FROM scrub_jobnumber WHERE created_on = %s AND job_id = %s "
                    "AND final_status = %s AND row_number > %s ORDER BY row_number LIMIT %s",
                    [job.created_on, job.pk, int(status), after, CHUNK],
                )
                rows = cur.fetchall()
            if not rows:
                break
            for row in rows:
                out = [f"{row[1]:010d}", FinalStatus(row[2]).label]
                i = 3
                for f in feats:
                    n = 1 + len(f.detail_columns)
                    status_value, details = row[i], tuple(row[i + 1:i + n])
                    out += checkers[f.code].export_values(status_value, details)
                    i += n
                yield out
            after = rows[-1][0]


def _rejected_rows(job) -> Iterator[list]:
    after = -1
    while True:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT row_number, raw_value, reason FROM scrub_rejectedrow "
                "WHERE created_on = %s AND job_id = %s AND row_number > %s ORDER BY row_number LIMIT %s",
                [job.created_on, job.pk, after, CHUNK],
            )
            rows = cur.fetchall()
        if not rows:
            break
        for row_number, raw, reason in rows:
            yield [row_number, raw, RejectReason(reason).label]
        after = rows[-1][0]
