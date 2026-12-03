"""BLA maintenance (Celery Beat)."""
import datetime as dt
import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.common.partitions import create_day_partitions, drop_day_partitions_before

from . import exports
from .checker import CLEAN_TABLE
from .models import BlaApiCall

log = logging.getLogger(__name__)


@shared_task(name="apps.bla.tasks.maintain_partitions")
def maintain_partitions() -> None:
    """Good numbers: create the next days, drop days older than BLA_CLEAN_DAYS (instant delete)."""
    today = timezone.localdate()
    create_day_partitions(CLEAN_TABLE, today - dt.timedelta(days=1), 9)
    # +1 day of safety: lookups also check checked_at, so nothing older than 7 days is used.
    drop_day_partitions_before(CLEAN_TABLE, today - dt.timedelta(days=settings.BLA_CLEAN_DAYS + 1))


@shared_task(name="apps.bla.tasks.delete_old_api_calls")
def delete_old_api_calls(batch: int = 10_000) -> int:
    cutoff = timezone.now() - dt.timedelta(days=settings.BLA_API_LOG_KEEP_DAYS)
    deleted = 0
    while True:
        ids = list(BlaApiCall.objects.filter(created_at__lt=cutoff).values_list("pk", flat=True)[:batch])
        if not ids:
            break
        deleted += BlaApiCall.objects.filter(pk__in=ids).delete()[0]
    if deleted:
        log.info("old BLA API call rows deleted: %s", deleted)
    return deleted


@shared_task(name="apps.bla.tasks.build_export")
def build_export(export_id: str) -> None:
    exports.build_export(export_id)


@shared_task(name="apps.bla.tasks.maintain_exports")
def maintain_exports() -> None:
    """Stuck exports -> failed. Files older than the keep period -> removed."""
    failed = exports.fail_stuck()
    removed = exports.delete_old_files()
    if failed or removed:
        log.info("exports maintenance failed=%s removed=%s", failed, removed)
