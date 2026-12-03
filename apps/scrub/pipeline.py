"""
File job pipeline (plan 03, section 6). Runs inside Celery tasks (see tasks.py).

    1. CLEANING    read file row by row -> COPY into a temp table -> one INSERT with
                   GROUP BY phone (duplicates removed by the database) -> counts
    2. CHECKING    N shards in parallel. Each shard takes the next batch of unchecked
                   numbers of its phone range, runs every selected feature, then writes
                   results + counters in ONE transaction. Cancel is checked before each batch.
    3. FINISHING   last shard done -> job completed

Every step can safely run again after a crash (rows already done are skipped).
"""
import logging
import math
import time

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone

from apps.common.partitions import ensure_day_partition

from . import registry
from .models import RUNNING_STATUSES, CheckStatus, FinalStatus, JobStatus, ScrubJob
from .phone import clean_phone
from .readers import cell_text, iter_rows
from .storage import local_copy

log = logging.getLogger(__name__)

JOB_NUMBER_TABLE = "scrub_jobnumber"
REJECTED_TABLE = "scrub_rejectedrow"
_RETRYABLE_SQLSTATES = {"40P01", "40001"}  # deadlock, serialization failure
RUNNING = [s.value for s in RUNNING_STATUSES]


# ======================================================================= helpers
def ensure_partitions(day) -> None:
    ensure_day_partition(JOB_NUMBER_TABLE, day)
    ensure_day_partition(REJECTED_TABLE, day)


def _fail(job_id, message: str) -> None:
    ScrubJob.objects.filter(pk=job_id, status__in=RUNNING).update(
        status=JobStatus.FAILED, error_message=message[:500], finished_at=timezone.now(),
        shards_pending=0,
    )


def final_status(statuses: list[int]) -> int:
    if any(s == CheckStatus.FLAGGED for s in statuses):
        return FinalStatus.FLAGGED
    if any(s == CheckStatus.ERROR for s in statuses):
        return FinalStatus.ERROR
    return FinalStatus.CLEAN


# ======================================================================= 1. cleaning
def clean_job(job_id) -> list[tuple[int, int, int]]:
    """Clean the job's file into scrub_jobnumber. Returns the shard ranges to check."""
    updated = ScrubJob.objects.filter(pk=job_id, status=JobStatus.PENDING).update(
        status=JobStatus.CLEANING, started_at=timezone.now(), heartbeat_at=timezone.now()
    )
    if not updated:
        log.info("clean_job skipped job=%s (not pending)", job_id)
        return []
    job = ScrubJob.objects.select_related("file").get(pk=job_id)
    try:
        counts = _load_numbers(job)
    except Exception as exc:  # unreadable file etc.
        log.exception("clean_job failed job=%s", job_id)
        _fail(job_id, f"The file could not be processed: {type(exc).__name__}.")
        return []

    if counts["valid"] == 0:
        ScrubJob.objects.filter(pk=job_id).update(
            status=JobStatus.FAILED, finished_at=timezone.now(),
            error_message="No valid numbers found in the file.", **_count_fields(counts),
        )
        return []

    shards = plan_shards(job, counts["valid"])
    rows = ScrubJob.objects.filter(pk=job_id, status=JobStatus.CLEANING).update(
        status=JobStatus.PROCESSING, heartbeat_at=timezone.now(), shards_pending=len(shards),
        **_count_fields(counts),
    )
    return shards if rows else []  # cancelled while cleaning -> nothing to check


def _count_fields(counts):
    return {
        "total_rows": counts["total"],
        "empty_count": counts["empty"],
        "invalid_count": counts["invalid"],
        "duplicate_count": counts["duplicates"],
        "valid_count": counts["valid"],
    }


def _load_numbers(job: ScrubJob) -> dict:
    """Stream the file into the big tables with COPY. One transaction: all or nothing."""
    ensure_partitions(job.created_on)
    column = job.phone_column
    stage = f"scrub_stage_{job.pk.hex}"
    total = empty = 0
    first_row = 2 if job.file.has_header else 1
    suffix = f".{job.file.file_type}"

    # S3: the file is copied to a temp file first (deleted afterwards); local disk: no copy.
    with local_copy(job.file.file, suffix=suffix) as path, transaction.atomic(), connection.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS "{stage}"')
        cur.execute(
            f'CREATE TEMP TABLE "{stage}" '
            "(row_number integer, phone bigint, raw text, reason smallint)"
        )
        raw_cursor = cur.cursor  # psycopg3 cursor (COPY support)
        with raw_cursor.copy(f'COPY "{stage}" (row_number, phone, raw, reason) FROM STDIN') as copy:
            for index, row in enumerate(iter_rows(path, job.file.file_type)):
                row_number = index + 1
                if row_number < first_row:
                    continue
                total += 1
                value = row[column] if column < len(row) else None
                cleaned = clean_phone(value)
                if cleaned.empty:
                    empty += 1
                elif cleaned.phone is not None:
                    copy.write_row((row_number, cleaned.phone, None, None))
                else:
                    copy.write_row((row_number, None, cell_text(value)[:64], int(cleaned.reason)))
        # Trailing empty rows of spreadsheets are not "rows" for the user.
        cur.execute(f'SELECT count(*) FILTER (WHERE phone IS NOT NULL), '
                    f'count(*) FILTER (WHERE reason IS NOT NULL) FROM "{stage}"')
        valid_total, invalid = cur.fetchone()
        cur.execute(
            f"INSERT INTO {JOB_NUMBER_TABLE} (created_on, job_id, phone, row_number) "
            f'SELECT %s, %s, phone, min(row_number) FROM "{stage}" '
            "WHERE phone IS NOT NULL GROUP BY phone",
            [job.created_on, job.pk],
        )
        unique = cur.rowcount
        cur.execute(
            f"INSERT INTO {REJECTED_TABLE} (created_on, job_id, row_number, raw_value, reason) "
            f'SELECT %s, %s, row_number, raw, reason FROM "{stage}" WHERE reason IS NOT NULL',
            [job.created_on, job.pk],
        )
        cur.execute(f'DROP TABLE IF EXISTS "{stage}"')

    return {
        "total": total,
        "empty": empty,
        "invalid": invalid,
        "duplicates": valid_total - unique,
        "valid": unique,
    }


def plan_shards(job: ScrubJob, valid: int) -> list[tuple[int, int, int]]:
    """Split the job's numbers into equal parts by phone value: [(shard, low, high), ...]."""
    wanted = max(1, min(settings.SCRUB_SHARDS, math.ceil(valid / settings.SCRUB_BATCH_SIZE)))
    if wanted == 1:
        return [(0, 0, 9_999_999_999)]
    fractions = [i / wanted for i in range(1, wanted)]
    with connection.cursor() as cur:
        cur.execute(
            f"SELECT percentile_disc(%s::float8[]) WITHIN GROUP (ORDER BY phone) "
            f"FROM {JOB_NUMBER_TABLE} WHERE created_on = %s AND job_id = %s",
            [fractions, job.created_on, job.pk],
        )
        cuts = sorted(set(cur.fetchone()[0] or []))
    bounds = [0] + [c + 1 for c in cuts] + [10_000_000_000]
    return [(i, bounds[i], bounds[i + 1] - 1) for i in range(len(bounds) - 1)]


# ======================================================================= 2. checking
def check_shard(job_id, low: int, high: int) -> bool:
    """Check every unchecked number of [low, high]. Returns True when this was the last shard."""
    job = ScrubJob.objects.get(pk=job_id)
    if job.status != JobStatus.PROCESSING:
        return False
    features = [registry.FEATURES[c] for c in job.features]
    checkers = {f.code: registry.checker_for(f.code) for f in features}
    ctx = registry.CheckContext(job_id=str(job.pk), branch_id=str(job.branch_id), user_id=str(job.created_by_id))
    after = low - 1

    while True:
        status = ScrubJob.objects.filter(pk=job_id).values_list("status", flat=True).first()
        if status != JobStatus.PROCESSING:  # cancelled or failed: stop cleanly
            log.info("shard stopped job=%s status=%s", job_id, status)
            return False
        with connection.cursor() as cur:
            cur.execute(
                f"SELECT phone FROM {JOB_NUMBER_TABLE} WHERE created_on = %s AND job_id = %s "
                "AND phone > %s AND phone <= %s AND final_status = 0 ORDER BY phone LIMIT %s",
                [job.created_on, job.pk, after, high, settings.SCRUB_BATCH_SIZE],
            )
            phones = [r[0] for r in cur.fetchall()]
        if not phones:
            break
        outcomes = {code: checker.check(phones, ctx) for code, checker in checkers.items()}
        _with_retry(lambda: _save_batch(job, features, phones, outcomes))
        after = phones[-1]

    left = _shard_done(job_id)
    return left == 0


def _save_batch(job, features, phones, outcomes) -> None:
    """Results of one batch: feature data + job rows + job counters, all or nothing.

    Only rows still unchecked are written (`final_status = 0`), and the counters are made
    from the rows really written (RETURNING) - so a batch that runs twice never counts twice.
    """
    rows = []
    for phone in phones:
        statuses, values = [], [phone]
        for feature in features:
            result = outcomes[feature.code].results.get(phone) or registry.error_result(feature)
            statuses.append(result.status)
            values.append(result.status)
            values.extend(result.details)
            if feature.from_cache_column:
                values.append(result.from_cache)
        values.append(final_status(statuses))
        rows.append(values)

    columns, types = [], []
    for feature in features:
        columns.append(feature.status_column)
        types.append("smallint")
        columns.extend(feature.detail_columns)
        types.extend("smallint" for _ in feature.detail_columns)
        if feature.from_cache_column:
            columns.append(feature.from_cache_column)
            types.append("boolean")
    columns.append("final_status")
    types.append("smallint")
    cache_column = next((f.from_cache_column for f in features if f.from_cache_column), None)

    arrays = [list(col) for col in zip(*rows)]
    unnest = ", ".join(f"%s::{t}[]" for t in ["bigint", *types])
    names = ", ".join(["phone", *columns])
    sets = ", ".join(f"{c} = v.{c}" for c in columns)
    returning = f"t.final_status, t.{cache_column}" if cache_column else "t.final_status, NULL"

    with transaction.atomic():
        for outcome in outcomes.values():
            outcome.save()
        with connection.cursor() as cur:
            cur.execute(
                f"UPDATE {JOB_NUMBER_TABLE} AS t SET {sets} "
                f"FROM unnest({unnest}) AS v({names}) "
                "WHERE t.created_on = %s AND t.job_id = %s AND t.phone = v.phone "
                f"AND t.final_status = 0 RETURNING {returning}",
                [*arrays, job.created_on, job.pk],
            )
            written = cur.fetchall()
        if not written:
            return
        ScrubJob.objects.filter(pk=job.pk).update(
            processed_count=F("processed_count") + len(written),
            clean_count=F("clean_count") + sum(1 for f, _ in written if f == FinalStatus.CLEAN),
            flagged_count=F("flagged_count") + sum(1 for f, _ in written if f == FinalStatus.FLAGGED),
            error_count=F("error_count") + sum(1 for f, _ in written if f == FinalStatus.ERROR),
            from_cache_count=F("from_cache_count") + sum(1 for _, c in written if c is True),
            from_api_count=F("from_api_count") + sum(1 for _, c in written if c is False),
            heartbeat_at=timezone.now(),
        )


def _with_retry(fn, attempts: int = 4) -> None:
    """Deadlocks can happen when many batches update the same counters: try again."""
    for attempt in range(1, attempts + 1):
        try:
            fn()
            return
        except OperationalError as exc:
            code = getattr(getattr(exc, "__cause__", None), "sqlstate", None)
            if code not in _RETRYABLE_SQLSTATES or attempt == attempts:
                raise
            time.sleep(0.2 * attempt)


def _shard_done(job_id) -> int:
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(
            "UPDATE scrub_scrubjob SET shards_pending = GREATEST(shards_pending - 1, 0) "
            "WHERE id = %s AND status = %s RETURNING shards_pending",
            [job_id, JobStatus.PROCESSING],
        )
        row = cur.fetchone()
    return row[0] if row else -1


# ======================================================================= 3. finishing
def finish_job(job_id) -> None:
    ScrubJob.objects.filter(pk=job_id, status=JobStatus.PROCESSING).update(
        status=JobStatus.COMPLETED, finished_at=timezone.now(), heartbeat_at=timezone.now()
    )
    log.info("job completed job=%s", job_id)
