"""
Celery tasks of the scrub engine.

Job tasks:          clean_job -> check_shard (xN, parallel) -> finish_job
Maintenance (Beat): fail_stuck_jobs, maintain_partitions, delete_old_files
"""
import datetime as dt
import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.common.partitions import create_day_partitions, drop_day_partitions_before

from . import pipeline
from .models import JobStatus, ScrubFile, ScrubJob

log = logging.getLogger(__name__)


@shared_task(name="apps.scrub.tasks.clean_job")
def clean_job(job_id: str) -> None:
    shards = pipeline.clean_job(job_id)
    for _shard, low, high in shards:
        check_shard.delay(job_id, low, high)


@shared_task(bind=True, name="apps.scrub.tasks.check_shard", max_retries=3)
def check_shard(self, job_id: str, low: int, high: int) -> None:
    try:
        last = pipeline.check_shard(job_id, low, high)
    except Exception as exc:
        if self.request.retries < self.max_retries:
            log.warning("check_shard retry job=%s err=%s", job_id, type(exc).__name__)
            raise self.retry(exc=exc, countdown=30 * (self.request.retries + 1))
        log.exception("check_shard failed job=%s", job_id)
        pipeline._fail(job_id, "Checking stopped because of an error. Please start the job again.")
        return
    if last:
        finish_job.delay(job_id)


@shared_task(name="apps.scrub.tasks.finish_job")
def finish_job(job_id: str) -> None:
    pipeline.finish_job(job_id)


# ======================================================================= maintenance
@shared_task(name="apps.scrub.tasks.fail_stuck_jobs")
def fail_stuck_jobs() -> int:
    """A job with no sign of life for too long is marked failed (worker crashed / stopped)."""
    now = timezone.now()
    minutes = settings.SCRUB_STUCK_MINUTES
    rules = [
        # never picked up by a worker
        (JobStatus.PENDING, "created_at", minutes, "The job did not start. Is the worker running?"),
        # reading a big file is one long step
        (JobStatus.CLEANING, "heartbeat_at", minutes * 4, "Reading the file took too long."),
        (JobStatus.PROCESSING, "heartbeat_at", minutes, "The job stopped making progress."),
    ]
    total = 0
    for status, field, limit, message in rules:
        total += ScrubJob.objects.filter(
            status=status, type="file", **{f"{field}__lt": now - dt.timedelta(minutes=limit)}
        ).update(status=JobStatus.FAILED, error_message=message, finished_at=now, shards_pending=0)
    if total:
        log.warning("stuck jobs marked failed: %s", total)
    return total


@shared_task(name="apps.scrub.tasks.maintain_partitions")
def maintain_partitions() -> None:
    today = timezone.localdate()
    keep_from = today - dt.timedelta(days=settings.SCRUB_FILE_KEEP_DAYS)
    for table in (pipeline.JOB_NUMBER_TABLE, pipeline.REJECTED_TABLE):
        create_day_partitions(table, today - dt.timedelta(days=1), 9)
        drop_day_partitions_before(table, keep_from)


@shared_task(name="apps.scrub.tasks.delete_old_files")
def delete_old_files(batch: int = 500) -> int:
    """Uploaded files are removed after the keep period. Job summaries stay forever."""
    cutoff = timezone.now() - dt.timedelta(days=settings.SCRUB_FILE_KEEP_DAYS)
    deleted = 0
    while True:
        files = list(
            ScrubFile.objects.filter(deleted_at__isnull=True, created_at__lt=cutoff)
            .order_by("created_at")[:batch]
        )
        if not files:
            break
        for f in files:
            if f.file:
                f.file.storage.delete(f.file.name)
        ScrubFile.objects.filter(pk__in=[f.pk for f in files]).update(deleted_at=timezone.now())
        deleted += len(files)
    if deleted:
        log.info("old upload files deleted: %s", deleted)
    return deleted
