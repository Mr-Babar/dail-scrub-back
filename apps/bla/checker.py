"""
BLA checker for the scrub engine (plan 03, sections 2.3 and 6).

Same life cycle as the old project:
    1. look in the database first   (BlaFlaggedNumber forever, BlaCleanNumber last 7 days)
    2. numbers not found -> BLA bulk API (in batches of BLA_BATCH_SIZE)
    3. good / bad rule -> save the answers + Data Bank

`check()` only reads and calls the API (no open transaction). `save()` runs inside the
engine's batch transaction, together with the job rows and counters.
"""
import datetime as dt
import logging
import math
import time

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.common.partitions import ensure_day_partition
from apps.scrub.models import CheckStatus
from apps.scrub.phone import format_phone
from apps.scrub.registry import CheckOutcome, PhoneResult

from . import bank, codes
from .client import BlaApiError, BlaClient
from .models import ApiCallKind, BankStatus, BlaApiCall
from .rules import classify

log = logging.getLogger(__name__)
CLEAN_TABLE = "bla_cleannumber"


def lookup_saved(phones: list[int]) -> dict[int, tuple]:
    """Saved answers: {phone: (status, reason_id, country_id, is_wireless)}."""
    found = {}
    with connection.cursor() as cur:
        cur.execute(
            "SELECT phone, reason_id, country_id, is_wireless FROM bla_flaggednumber WHERE phone = ANY(%s)",
            [phones],
        )
        for phone, reason_id, country_id, wireless in cur.fetchall():
            found[phone] = (BankStatus.FLAGGED, reason_id, country_id, wireless)
        rest = [p for p in phones if p not in found]
        if rest:
            days = settings.BLA_CLEAN_DAYS
            cur.execute(
                f"SELECT DISTINCT ON (phone) phone, reason_id, country_id, is_wireless FROM {CLEAN_TABLE} "
                "WHERE phone = ANY(%s) AND checked_on >= %s AND checked_at > %s "
                "ORDER BY phone, checked_at DESC",
                [rest, timezone.localdate() - dt.timedelta(days=days), timezone.now() - dt.timedelta(days=days)],
            )
            for phone, reason_id, country_id, wireless in cur.fetchall():
                found[phone] = (BankStatus.CLEAN, reason_id, country_id, wireless)
    return found


def big_call_timeout(numbers: int) -> int:
    """A call with 50,000 numbers needs more time than one with 1,000."""
    return max(settings.BLA_TIMEOUT_SECONDS, math.ceil(numbers / 1000) * settings.BLA_SECONDS_PER_1000)


class BlaChecker:
    def __init__(self, client: BlaClient | None = None):
        self.client = client or BlaClient()

    # ------------------------------------------------------------------ engine API
    def check(self, phones: list[int], ctx, fetched: set[int] | None = None) -> CheckOutcome:
        """Answers for `phones`: saved answers first, the API for the rest.

        `fetched` (big-call mode): the API was ALREADY called by `fetch()` for this part and
        its answers are saved - so no API call here. Numbers in `fetched` count as "from API".
        """
        saved = lookup_saved(phones)
        missing = [p for p in phones if p not in saved]
        fresh: dict[int, tuple] = {}
        failed: set[int] = set()
        kind = ApiCallKind.SINGLE if len(phones) == 1 else ApiCallKind.BULK
        size = settings.BLA_BATCH_SIZE
        for start in range(0, len(missing) if fetched is None else 0, size):
            chunk = missing[start:start + size]
            answer = self._call(chunk, ctx, kind)
            if answer is None:
                failed.update(chunk)
                continue
            fresh.update(self._read(chunk, answer))

        results = {}
        for p in phones:
            if p in saved:
                s, reason_id, country_id, _w = saved[p]
                from_cache = fetched is None or p not in fetched
                results[p] = PhoneResult(CheckStatus(s), (reason_id, country_id), from_cache=from_cache)
            elif p in fresh:
                s, reason_id, country_id, _w = fresh[p]
                results[p] = PhoneResult(CheckStatus(s), (reason_id, country_id), from_cache=False)
            else:
                results[p] = PhoneResult(CheckStatus.ERROR, (None, None), from_cache=None)

        if fresh:
            ensure_day_partition(CLEAN_TABLE, timezone.localdate())  # DDL outside the batch transaction
        now = timezone.now()

        def save():
            self._save_answers(fresh, now)
            rows = [(p, *saved[p][:3]) for p in phones if p in saved]
            rows += [(p, *fresh[p][:3]) for p in phones if p in fresh]
            bank.record(branch_id=ctx.branch_id, user_id=ctx.user_id, rows=rows, now=now)

        return CheckOutcome(results=results, _save=save)

    # ------------------------------------------------------------------ big-call mode (files)
    def missing(self, phones: list[int]) -> list[int]:
        """Numbers with NO saved answer (database first): only these go to the API."""
        saved = lookup_saved(phones)
        return [p for p in phones if p not in saved]

    def fetch(self, phones: list[int], ctx) -> set[int]:
        """EXACTLY ONE API call with all these numbers (like the old project), whatever the size.
        Answers are SAVED IMMEDIATELY in their own transaction, so if the worker stops after
        this, the numbers are never paid for again.
        Returns the numbers that got an answer (the others become "error")."""
        if not phones:
            return set()
        fresh: dict[int, tuple] = {}
        answer = self._call(phones, ctx, ApiCallKind.BULK, timeout=big_call_timeout(len(phones)))
        if answer is not None:
            fresh.update(self._read(phones, answer))
        if fresh:
            ensure_day_partition(CLEAN_TABLE, timezone.localdate())
            now = timezone.now()
            items = list(fresh.items())
            for start in range(0, len(items), settings.SCRUB_BATCH_SIZE):  # saved in batches
                with transaction.atomic():
                    self._save_answers(dict(items[start:start + settings.SCRUB_BATCH_SIZE]), now)
        return set(fresh)

    def describe(self, details: tuple) -> dict:
        reason_id, country_id = details
        return {"reason": codes.code_for("reason", reason_id), "country": codes.code_for("country", country_id)}

    def export_headers(self) -> list[str]:
        return ["bla_status", "bla_reason", "bla_country"]

    def export_values(self, status, details: tuple) -> list:
        reason_id, country_id = details
        label = CheckStatus(status).label if status is not None else ""
        return [label, codes.code_for("reason", reason_id), codes.code_for("country", country_id)]

    # ------------------------------------------------------------------ internals
    def _call(self, chunk, ctx, kind, timeout=None):
        started = time.monotonic()
        try:
            answer = self.client.bulk_lookup([format_phone(p) for p in chunk], timeout=timeout)
        except BlaApiError as exc:
            self._log_call(ctx, kind, chunk, started, success=False, status=exc.http_status,
                           attempts=exc.attempts, error=str(exc))
            log.error("bla api failed numbers=%s error=%s", len(chunk), str(exc)[:200])
            return None
        self._log_call(ctx, kind, chunk, started, success=True, status=answer.http_status, attempts=answer.attempts)
        return answer

    @staticmethod
    def _log_call(ctx, kind, chunk, started, *, success, status, attempts, error=""):
        BlaApiCall.objects.create(
            branch_id=ctx.branch_id, job_id=ctx.job_id, user_id=ctx.user_id, kind=kind,
            numbers_sent=len(chunk), attempts=attempts, http_status=status, success=success,
            duration_ms=int((time.monotonic() - started) * 1000), error=error[:255],
        )

    @staticmethod
    def _read(chunk, answer) -> dict[int, tuple]:
        decided = {}
        for p in chunk:
            text = format_phone(p)
            status, reason = classify(text, answer.suppressed, answer.reasons)
            country = (answer.carriers.get(text) or {}).get("country")
            decided[p] = (status, reason, country, text in answer.wireless)
        reason_ids = codes.ids_for("reason", [d[1] for d in decided.values()])
        country_ids = codes.ids_for("country", [d[2] for d in decided.values()])
        return {
            p: (s, reason_ids.get(codes._norm(r)), country_ids.get(codes._norm(c)), w)
            for p, (s, r, c, w) in decided.items()
        }

    @staticmethod
    def _save_answers(fresh: dict[int, tuple], now) -> None:
        flagged = sorted((p, v) for p, v in fresh.items() if v[0] == BankStatus.FLAGGED)
        clean = sorted((p, v) for p, v in fresh.items() if v[0] == BankStatus.CLEAN)
        with connection.cursor() as cur:
            if flagged:
                cur.execute(
                    """
                    INSERT INTO bla_flaggednumber (phone, reason_id, country_id, is_wireless, checked_at)
                    SELECT v.phone, v.r, v.c, v.w, %s
                    FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::boolean[]) AS v(phone, r, c, w)
                    ON CONFLICT (phone) DO UPDATE SET reason_id = EXCLUDED.reason_id,
                        country_id = EXCLUDED.country_id, is_wireless = EXCLUDED.is_wireless,
                        checked_at = EXCLUDED.checked_at
                    """,
                    [now, [p for p, _ in flagged], [v[1] for _, v in flagged],
                     [v[2] for _, v in flagged], [v[3] for _, v in flagged]],
                )
            if clean:
                cur.execute(
                    f"""
                    INSERT INTO {CLEAN_TABLE} (checked_on, phone, reason_id, country_id, is_wireless, checked_at)
                    SELECT %s, v.phone, v.r, v.c, v.w, %s
                    FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::boolean[]) AS v(phone, r, c, w)
                    ON CONFLICT (phone, checked_on) DO UPDATE SET reason_id = EXCLUDED.reason_id,
                        country_id = EXCLUDED.country_id, is_wireless = EXCLUDED.is_wireless,
                        checked_at = EXCLUDED.checked_at
                    """,
                    [timezone.localdate(now), now, [p for p, _ in clean], [v[1] for _, v in clean],
                     [v[2] for _, v in clean], [v[3] for _, v in clean]],
                )
