"""TCPA maintenance (Celery Beat)."""
import datetime as dt
import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.common.partitions import create_day_partitions, drop_day_partitions_before
from apps.scrub.models import CheckStatus

from .checker import CLEAN_TABLE
from .models import TcpaApiCall, TcpaNameSearch, TcpaRemoteJob

log = logging.getLogger(__name__)


@shared_task(name="apps.tcpa.tasks.maintain_partitions")
def maintain_partitions() -> None:
    """Good numbers: create the next days, drop days older than TCPA_CLEAN_DAYS (instant delete)."""
    today = timezone.localdate()
    create_day_partitions(CLEAN_TABLE, today - dt.timedelta(days=1), 9)
    drop_day_partitions_before(CLEAN_TABLE, today - dt.timedelta(days=settings.TCPA_CLEAN_DAYS + 1))


def _delete_in_batches(queryset, batch: int) -> int:
    """Short transactions: never one huge DELETE that locks the table for long."""
    deleted = 0
    while True:
        ids = list(queryset.values_list("pk", flat=True)[:batch])
        if not ids:
            return deleted
        deleted += queryset.model.objects.filter(pk__in=ids).delete()[0]


@shared_task(name="apps.tcpa.tasks.cleanup")
def cleanup(batch: int = 10_000) -> dict:
    """API call log older than TCPA_API_LOG_KEEP_DAYS; TCPA queued-job records older than 30 days
    (any state: a job that old is finished or abandoned, e.g. its scrub job was cancelled);
    GOOD name + number answers older than TCPA_CLEAN_DAYS (bad ones are kept forever)."""
    now = timezone.now()
    calls = _delete_in_batches(
        TcpaApiCall.objects.filter(created_at__lt=now - dt.timedelta(days=settings.TCPA_API_LOG_KEEP_DAYS)), batch)
    jobs = TcpaRemoteJob.objects.filter(submitted_at__lt=now - dt.timedelta(days=30)).delete()[0]
    names = _delete_in_batches(TcpaNameSearch.objects.filter(
        status=CheckStatus.CLEAN, checked_at__lt=now - dt.timedelta(days=settings.TCPA_CLEAN_DAYS)), batch)
    if calls or jobs or names:
        log.info("tcpa cleanup api_calls=%s remote_jobs=%s name_searches=%s", calls, jobs, names)
    return {"api_calls": calls, "remote_jobs": jobs, "name_searches": names}
