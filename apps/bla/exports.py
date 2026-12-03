"""
Data Bank background exports (plan 03, section 9).

A Data Bank can hold millions (later billions) of numbers. Streaming that inside a web
request would keep a web worker busy for a long time and can be cut by proxy time limits.
So the file is built by a Celery worker:

    1. create   -> BlaExport (pending) + task queued           (POST /bla/bank/exports/)
    2. build    -> worker writes the CSV to private storage,  (progress every 5,000 rows)
                   then marks it completed
    3. download -> one-time link (60 s), the file is streamed from disk
    4. cleanup  -> files removed after SCRUB_FILE_KEEP_DAYS (row kept as "expired")
"""
import csv
import datetime as dt
import logging
import os
import tempfile

from django.conf import settings
from django.core.files import File
from django.db import connection, transaction
from django.http import FileResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.audit import services as audit
from apps.audit.models import AuditAction
from apps.rbac import services as rbac
from apps.scrub import downloads
from apps.scrub.exceptions import DownloadLinkExpired

from . import services
from .models import COMPANY_SCOPE, EXPORT_ACTIVE, MAX_EXPORT_AREA_CODES, BlaExport, ExportState

log = logging.getLogger(__name__)
HEADER = ["phone", "status", "reason", "country", "first_checked_at", "last_checked_at"]
PROGRESS_EVERY = 5000


class ExportLimit(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "export_in_progress"
    default_detail = "You already have exports being prepared. Wait until one is ready."


class ExportNotReady(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "export_not_ready"
    default_detail = "This export is not ready to download."


# ======================================================================= create
def expected_rows(branch_id, status_filter, areas) -> int:
    sql = "SELECT COALESCE(sum(total), 0) FROM bla_bankcounter WHERE scope_id = %s"
    args = [branch_id or COMPANY_SCOPE]
    if status_filter is not None:
        sql += " AND status = %s"
        args.append(status_filter)
    if areas:
        sql += " AND area_code = ANY(%s)"
        args.append(list(areas))
    with connection.cursor() as cur:
        cur.execute(sql, args)
        return int(cur.fetchone()[0])


def create_export(*, actor, data: dict, request=None) -> BlaExport:
    branch_id = services.resolve_scope(actor, data.get("branch"))
    status_filter = services._parse_status(data.get("status"))
    raw = data.get("area_codes") or []
    if not isinstance(raw, list):
        raise ValidationError({"area_codes": ["Send a list of area codes."]})
    if len(raw) > MAX_EXPORT_AREA_CODES:
        raise ValidationError({"area_codes": [f"At most {MAX_EXPORT_AREA_CODES} area codes."]})
    areas = sorted({services._parse_area(c) for c in raw})

    running = BlaExport.objects.filter(created_by=actor, state__in=[s.value for s in EXPORT_ACTIVE]).count()
    if running >= settings.BLA_EXPORT_MAX_RUNNING_PER_USER:
        raise ExportLimit()

    export = BlaExport.objects.create(
        created_by=actor, branch_id=branch_id, status_filter=status_filter, area_codes=areas,
        total_rows=expected_rows(branch_id, status_filter, areas),
    )
    audit.record(
        actor=actor, action=AuditAction.BLA_BANK_EXPORTED, target=export, branch_id=branch_id,
        request=request,
        changes={
            "scope": "company" if branch_id is None else "branch",
            "status": data.get("status") or "all",
            "area_codes": [f"{a:03d}" for a in areas][:50],
            "expected_rows": export.total_rows,
        },
    )
    transaction.on_commit(lambda: _enqueue(export.pk))
    return export


def _enqueue(export_id) -> None:
    from .tasks import build_export

    try:
        build_export.delay(str(export_id))
    except Exception:
        log.exception("could not queue export=%s", export_id)
        _fail(export_id, "The background service is not reachable. Please try again in a few minutes.")


def _fail(export_id, message: str) -> None:
    BlaExport.objects.filter(pk=export_id, state__in=[s.value for s in EXPORT_ACTIVE]).update(
        state=ExportState.FAILED, error_message=message[:500], finished_at=timezone.now()
    )


# ======================================================================= build (worker)
def build_export(export_id) -> None:
    now = timezone.now()
    if not BlaExport.objects.filter(pk=export_id, state=ExportState.PENDING).update(
        state=ExportState.RUNNING, started_at=now, heartbeat_at=now
    ):
        return  # already built / failed / picked up by another worker
    export = BlaExport.objects.get(pk=export_id)
    branch = str(export.branch_id) if export.branch_id else None
    written = 0
    # Built in a temp file first; only a COMPLETE file is handed to the storage (disk or S3).
    fd, temp = tempfile.mkstemp(suffix=".csv", prefix="bla-export-")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(HEADER)
            for row in services._bank_rows(branch, export.status_filter, export.area_codes):
                writer.writerow([downloads.safe_cell(v) for v in row])
                written += 1
                if written % PROGRESS_EVERY == 0:
                    BlaExport.objects.filter(pk=export.pk).update(
                        written_rows=written, heartbeat_at=timezone.now()
                    )
        size = os.path.getsize(temp)
        with open(temp, "rb") as fh:
            name = export.file.storage.save(export.file.field.generate_filename(export, "export.csv"), File(fh))
    except Exception as exc:
        log.exception("export failed export=%s", export.pk)
        _fail(export.pk, f"The export could not be created: {type(exc).__name__}.")
        return
    finally:
        if os.path.exists(temp):
            os.remove(temp)
    BlaExport.objects.filter(pk=export.pk, state=ExportState.RUNNING).update(
        state=ExportState.COMPLETED, file=name, size_bytes=size,
        written_rows=written, finished_at=timezone.now(), heartbeat_at=timezone.now(),
    )
    log.info("export completed export=%s rows=%s", export.pk, written)


# ======================================================================= download
def visible_exports(user):
    """Exports are personal: you see the ones you asked for."""
    return BlaExport.objects.filter(created_by=user).select_related("branch")


def create_download_link(*, actor, export: BlaExport) -> dict:
    if export.state == ExportState.EXPIRED:
        raise DownloadLinkExpired("This export was removed after the keep period. Create a new one.")
    if export.state != ExportState.COMPLETED:
        raise ExportNotReady()
    return downloads.create_link(user=actor, kind="bla_export", params={"export_id": str(export.pk)})


def export_download(user, params):
    """Runs when the one-time link is opened: access is checked again, right now."""
    rbac.require_permissions(user, ["bla.bank.download"])
    export = visible_exports(user).filter(pk=params["export_id"], state=ExportState.COMPLETED).first()
    if export is None:
        raise NotFound()
    # A Branch Head / Employee who moved to another branch loses the old branch's exports.
    if not user.can_access_all_branches and export.branch_id != user.branch_id:
        raise NotFound()
    name = f"bla_data_bank_{timezone.localtime(export.created_at):%Y%m%d_%H%M}.csv"
    return file_response(export, name)


def file_response(export: BlaExport, filename: str) -> FileResponse:
    """Streamed from disk in chunks by Django (constant memory, any file size)."""
    response = FileResponse(export.file.open("rb"), as_attachment=True, filename=filename,
                            content_type="text/csv; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


# ======================================================================= maintenance
def delete_old_files(batch: int = 200) -> int:
    cutoff = timezone.now() - dt.timedelta(days=settings.SCRUB_FILE_KEEP_DAYS)
    removed = 0
    while True:
        old = list(BlaExport.objects.filter(state=ExportState.COMPLETED, finished_at__lt=cutoff)[:batch])
        if not old:
            break
        for export in old:
            if export.file:
                export.file.storage.delete(export.file.name)
        BlaExport.objects.filter(pk__in=[e.pk for e in old]).update(state=ExportState.EXPIRED, file="")
        removed += len(old)
    return removed


def fail_stuck() -> int:
    now = timezone.now()
    minutes = settings.SCRUB_STUCK_MINUTES
    total = BlaExport.objects.filter(
        state=ExportState.PENDING, created_at__lt=now - dt.timedelta(minutes=minutes)
    ).update(state=ExportState.FAILED, finished_at=now, error_message="The export did not start. Is the worker running?")
    total += BlaExport.objects.filter(
        state=ExportState.RUNNING, heartbeat_at__lt=now - dt.timedelta(minutes=minutes)
    ).update(state=ExportState.FAILED, finished_at=now, error_message="The export stopped making progress.")
    return total
