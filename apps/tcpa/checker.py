"""
TCPA Litigator checker for the scrub engine (plan 04, section 4). Same life cycle as BLA:

    1. database first   (TcpaLitigatorFlagged forever, TcpaLitigatorClean last 7 days)
    2. numbers not found -> TCPA API
    3. status-code rule  -> save answers (bad forever, good 7 days). No Data Bank.

Single search with a CONTACT NAME (decision 2026-12-05): database first by number + name
(TcpaNameSearch; capitals / extra spaces ignored). A name not searched before with this number
goes to TCPA with the name. Its answer is saved for the number + name AND for the number.
Without a name: database first by number, like BLA. A number-only answer that is BAD and has
the person's name (litigator numbers, e.g. "John Vitorino") is also saved under that name, so a
later search with that number + name is free.

Files use the engine's big-call mode (`missing()` + `fetch()`): each part makes ONE request -
up to TCPA_SMALL_LIST_MAX numbers with small_list (answer right away), otherwise a TCPA queued
job. The job_key is saved (TcpaRemoteJob) the moment TCPA gives it, so a restarted part keeps
waiting for the SAME job and never pays twice. The webhook marks the job ready; polling is the
safety net.
"""
import datetime as dt
import hashlib
import logging
import time

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.partitions import ensure_day_partition
from apps.scrub.models import CheckStatus, JobStatus, ScrubJob
from apps.scrub.phone import format_phone
from apps.scrub.registry import CheckOutcome, PhoneResult

from . import codes, rules
from .client import Record, TcpaApiError, TcpaClient
from .models import (
    CallKind, CodeKind, NameSource, RemoteState, TcpaApiCall, TcpaNameSearch, TcpaRemoteJob, name_key,
)

log = logging.getLogger(__name__)
CLEAN_TABLE = "tcpa_litigatorclean"
FLAGGED_TABLE = "tcpa_litigatorflagged"
_TICK_SECONDS = 2  # how often a waiting part looks at the database for the webhook


def lookup_saved(phones: list[int]) -> dict[int, tuple]:
    """Saved answers: {phone: (status, reason_id)}."""
    found = {}
    with connection.cursor() as cur:
        cur.execute(f"SELECT phone, reason_id FROM {FLAGGED_TABLE} WHERE phone = ANY(%s)", [phones])
        for phone, reason_id in cur.fetchall():
            found[phone] = (CheckStatus.FLAGGED, reason_id)
        rest = [p for p in phones if p not in found]
        if rest:
            days = settings.TCPA_CLEAN_DAYS
            cur.execute(
                f"SELECT DISTINCT ON (phone) phone, reason_id FROM {CLEAN_TABLE} "
                "WHERE phone = ANY(%s) AND checked_on >= %s AND checked_at > %s ORDER BY phone, checked_at DESC",
                [rest, timezone.localdate() - dt.timedelta(days=days), timezone.now() - dt.timedelta(days=days)],
            )
            for phone, reason_id in cur.fetchall():
                found[phone] = (CheckStatus.CLEAN, reason_id)
    return found


def lookup_name_saved(phones: list[int], key: str) -> dict[int, tuple]:
    """Saved answers of earlier "name + number" searches with this name: {phone: (status, reason_id)}.
    Bad answers count forever, good ones for TCPA_CLEAN_DAYS."""
    fresh_after = timezone.now() - dt.timedelta(days=settings.TCPA_CLEAN_DAYS)
    rows = (TcpaNameSearch.objects.filter(phone__in=phones, name_key=key)
            .filter(Q(status=CheckStatus.FLAGGED) | Q(checked_at__gt=fresh_after))
            .values_list("phone", "status", "reason_id"))
    return {phone: (CheckStatus(status), reason_id) for phone, status, reason_id in rows}


def sub_user(ctx) -> str:
    """TCPA groups its own statistics by sub_user (max 16 chars) -> per branch."""
    return f"br-{str(ctx.branch_id).replace('-', '')[:12]}"


class TcpaChecker:
    def __init__(self, client: TcpaClient | None = None):
        self.client = client or TcpaClient()

    # ------------------------------------------------------------------ engine API
    def check(self, phones: list[int], ctx, fetched: set[int] | None = None) -> CheckOutcome:
        name = getattr(ctx, "contact_name", "") or ""
        # TCPA gets the name only with ONE number (single search): only then is it a name + number answer
        key = name_key(name) if fetched is None and len(phones) == 1 else ""
        saved = lookup_name_saved(phones, key) if key else lookup_saved(phones)
        missing = [p for p in phones if p not in saved]
        fresh: dict[int, Record] = {}
        if fetched is None and missing:
            fresh = self._ask(missing, ctx, name)
        resolved = self._resolve(fresh)

        results = {}
        for p in phones:
            if p in saved:
                status, reason_id = saved[p]
                from_cache = fetched is None or p not in fetched
                results[p] = PhoneResult(CheckStatus(status), (reason_id,), from_cache=from_cache)
            elif p in resolved:
                status, reason_id = resolved[p]
                results[p] = PhoneResult(CheckStatus(status), (reason_id,), from_cache=False)
            else:
                results[p] = PhoneResult(CheckStatus.ERROR, (None,), from_cache=None)

        if fresh:
            ensure_day_partition(CLEAN_TABLE, timezone.localdate())  # DDL outside the batch transaction
        now = timezone.now()

        def save():
            self._save_answers(resolved, now)
            self._save_name_answers(self._name_rows(key, fresh, resolved), now)

        return CheckOutcome(results=results, _save=save)

    def missing(self, phones: list[int]) -> list[int]:
        """Numbers with NO saved answer (database first): only these go to TCPA."""
        saved = lookup_saved(phones)
        return [p for p in phones if p not in saved]

    def fetch(self, phones: list[int], ctx) -> set[int]:
        """ONE TCPA request for these numbers (big-call mode). Answers are saved immediately.
        Returns the numbers that got an answer (the others become "error")."""
        if not phones:
            return set()
        remote = None
        if len(phones) <= settings.TCPA_SMALL_LIST_MAX:
            fresh = self._call_small(phones, ctx)
        else:
            fresh, remote, already_saved = self._big_job(phones, ctx)
            if already_saved is not None:
                return already_saved  # fetched + saved before a restart: never saved / paid again
            if fresh is None:
                return set()  # failed / cancelled / waited too long: these numbers become "error"
        if fresh:
            ensure_day_partition(CLEAN_TABLE, timezone.localdate())
            items = list(self._resolve(fresh).items())
            now = timezone.now()
            size = settings.SCRUB_BATCH_SIZE
            for start in range(0, len(items), size):
                with transaction.atomic():
                    self._save_answers(dict(items[start:start + size]), now)
        if remote is not None:
            # only AFTER the answers are saved: a crash before this re-reads the same TCPA job
            TcpaRemoteJob.objects.filter(pk=remote.pk).update(state=RemoteState.FETCHED, fetched_at=timezone.now())
        return set(fresh) & set(phones)

    def describe(self, details: tuple) -> dict:
        (reason_id,) = details
        return {"reason": codes.text_for(reason_id)}

    def export_headers(self) -> list[str]:
        return ["tcpa_status", "tcpa_reason"]

    def export_values(self, status, details: tuple) -> list:
        (reason_id,) = details
        label = CheckStatus(status).label if status is not None else ""
        return [label, codes.text_for(reason_id)]

    # ------------------------------------------------------------------ asking TCPA
    def _ask(self, missing: list[int], ctx, name: str) -> dict[int, Record]:
        if len(missing) == 1:
            return self._call(CallKind.SINGLE, missing, ctx,
                              lambda: self.client.single(format_phone(missing[0]), name, sub_user(ctx)))
        fresh = {}
        size = settings.TCPA_SMALL_LIST_MAX
        for start in range(0, len(missing), size):
            fresh.update(self._call_small(missing[start:start + size], ctx))
        return fresh

    def _call_small(self, phones, ctx) -> dict[int, Record]:
        return self._call(CallKind.SMALL_LIST, phones, ctx,
                          lambda: self.client.small_list([format_phone(p) for p in phones], sub_user(ctx)))

    def _call(self, kind, phones, ctx, request) -> dict[int, Record]:
        started = time.monotonic()
        try:
            answer = request()
        except TcpaApiError as exc:
            self._log(ctx, kind, len(phones), started, success=False, error=exc)
            log.error("tcpa %s failed numbers=%s error=%s", CallKind(kind).label, len(phones), str(exc)[:200])
            return {}
        self._log(ctx, kind, len(phones), started, success=True,
                  meta={"http_status": answer.http_status, "attempts": answer.attempts, "server": answer.server})
        wanted = set(phones)
        return {p: r for p, r in answer.records.items() if p in wanted}

    def _big_job(self, phones: list[int], ctx):
        """Submit (or find again) the TCPA queued job for exactly these numbers, then wait.
        Returns (answers or None, remote job, already_saved) - answers None = no answer (failed,
        cancelled, waited too long); already_saved is set only when the job's answers were
        fetched AND saved before a restart."""
        request_hash = hashlib.sha256(",".join(map(str, sorted(phones))).encode()).hexdigest()
        remote = TcpaRemoteJob.objects.filter(scrub_job_id=ctx.job_id, request_hash=request_hash).first()
        if remote is None or remote.state == RemoteState.FAILED:
            started = time.monotonic()
            try:
                job_key, meta = self.client.submit([format_phone(p) for p in phones], sub_user(ctx))
            except TcpaApiError as exc:
                self._log(ctx, CallKind.BIG_LIST, len(phones), started, success=False, error=exc)
                log.error("tcpa big list failed numbers=%s error=%s", len(phones), str(exc)[:200])
                return None, None, None
            self._log(ctx, CallKind.BIG_LIST, len(phones), started, success=True, meta=meta, job_key=job_key)
            if remote is not None:
                remote.delete()
            try:
                remote = TcpaRemoteJob.objects.create(
                    job_key=job_key, scrub_job_id=ctx.job_id, request_hash=request_hash, numbers=len(phones)
                )
            except IntegrityError:  # the webhook may have arrived first... or a duplicate run
                remote = TcpaRemoteJob.objects.get(job_key=job_key)
            log.info("tcpa big job submitted key=%s numbers=%s", job_key, len(phones))
        elif remote.state == RemoteState.FETCHED:
            saved = lookup_saved(phones)
            return {}, remote, {p for p in phones if p in saved}
        return self._wait(remote, phones, ctx), remote, None

    def _wait(self, remote: TcpaRemoteJob, phones: list[int], ctx) -> dict[int, Record] | None:
        """Wait for TCPA's queued job: the webhook marks it READY (fetched within ~2 seconds);
        polling every TCPA_POLL_SECONDS(_WITH_WEBHOOK) is the safety net. None = no answer."""
        interval = (settings.TCPA_POLL_SECONDS_WITH_WEBHOOK if settings.TCPA_WEBHOOK_SECRET
                    else settings.TCPA_POLL_SECONDS)
        deadline = time.monotonic() + settings.TCPA_JOB_MAX_WAIT_MINUTES * 60
        last_poll = 0.0
        first = True
        while time.monotonic() < deadline:
            remote.refresh_from_db(fields=["state", "error"])
            if remote.state == RemoteState.FAILED:
                log.error("tcpa job failed key=%s error=%s", remote.job_key, remote.error)
                return None
            job_status = ScrubJob.objects.filter(pk=ctx.job_id).values_list("status", flat=True).first()
            if job_status not in (JobStatus.PROCESSING, JobStatus.CLEANING):
                return None  # cancelled: stop waiting (TCPA keeps the result; nothing is paid twice)
            ready = remote.state == RemoteState.READY
            if first or ready or time.monotonic() - last_poll >= interval:
                first = False
                last_poll = time.monotonic()
                started = time.monotonic()
                try:
                    answer, meta = self.client.result(remote.job_key, remote.numbers)
                except TcpaApiError as exc:
                    self._log(ctx, CallKind.RESULT, 0, started, success=False, error=exc, job_key=remote.job_key)
                    TcpaRemoteJob.objects.filter(pk=remote.pk).update(state=RemoteState.FAILED, error=str(exc)[:255])
                    log.error("tcpa result failed key=%s error=%s", remote.job_key, str(exc)[:200])
                    return None
                self._log(ctx, CallKind.RESULT, 0, started, success=True, meta=meta, job_key=remote.job_key)
                TcpaRemoteJob.objects.filter(pk=remote.pk).update(last_polled_at=timezone.now())
                if answer is not None:
                    wanted = set(phones)
                    return {p: r for p, r in answer.records.items() if p in wanted}
                if ready:  # webhook came but TCPA still says "in queue": back to normal polling
                    TcpaRemoteJob.objects.filter(pk=remote.pk, state=RemoteState.READY).update(
                        state=RemoteState.QUEUED)
            ScrubJob.objects.filter(pk=ctx.job_id).update(heartbeat_at=timezone.now())
            time.sleep(_TICK_SECONDS)
        TcpaRemoteJob.objects.filter(pk=remote.pk).update(state=RemoteState.FAILED, error="Waited too long.")
        log.error("tcpa job timed out key=%s", remote.job_key)
        return None

    # ------------------------------------------------------------------ saving
    @staticmethod
    def _resolve(fresh: dict[int, Record]) -> dict[int, tuple]:
        """Record -> (status, reason_id). Reason ids are made here, outside the batch transaction."""
        decided = {p: rules.classify(r.codes, r.unclear) for p, r in fresh.items()}
        reason_ids = codes.ids_for(CodeKind.REASON, [reason for _, reason in decided.values()])
        return {p: (status, reason_ids.get(reason)) for p, (status, reason) in decided.items()}

    @staticmethod
    def _save_answers(resolved: dict[int, tuple], now) -> None:
        """Bad -> kept forever, good -> today's day partition (7 days). Phone order = same lock order
        in every worker (no deadlocks)."""
        rows = sorted(resolved.items())
        flagged = [(p, reason_id, now) for p, (status, reason_id) in rows if status == CheckStatus.FLAGGED]
        clean = [(timezone.localdate(now), p, reason_id, now)
                 for p, (status, reason_id) in rows if status == CheckStatus.CLEAN]
        with connection.cursor() as cur:
            if flagged:
                cur.executemany(
                    f"INSERT INTO {FLAGGED_TABLE} (phone, reason_id, checked_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (phone) DO UPDATE SET reason_id = EXCLUDED.reason_id, checked_at = EXCLUDED.checked_at",
                    flagged,
                )
            if clean:
                cur.executemany(
                    f"INSERT INTO {CLEAN_TABLE} (checked_on, phone, reason_id, checked_at) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (phone, checked_on) DO UPDATE SET reason_id = EXCLUDED.reason_id, "
                    "checked_at = EXCLUDED.checked_at",
                    clean,
                )

    @staticmethod
    def _name_rows(key: str, fresh: dict[int, Record], resolved: dict[int, tuple]) -> dict[tuple, tuple]:
        """Number + name answers to save: {(phone, name_key): (status, reason_id, source)}.
            name + number search -> the answer, under the typed name
            number-only search   -> a BAD answer also under the name TCPA gave for the number
        Names in the answer of a name search are not used: TCPA writes the sent name back into
        first_name there. A good answer is never saved under a name (TCPA sends none with it)."""
        if key:
            return {(p, key): (status, reason_id, NameSource.SEARCH) for p, (status, reason_id) in resolved.items()}
        rows = {}
        for p, (status, reason_id) in resolved.items():
            if status != CheckStatus.FLAGGED:
                continue
            for name in fresh[p].names:
                if k := name_key(name):
                    rows[(p, k)] = (status, reason_id, NameSource.TCPA_ANSWER)
        return rows

    @staticmethod
    def _save_name_answers(rows: dict[tuple, tuple], now) -> None:
        """One row per number + name; a newer answer replaces the old one."""
        objs = [TcpaNameSearch(phone=p, name_key=k, status=status, reason_id=reason_id, source=source,
                               checked_at=now)
                for (p, k), (status, reason_id, source) in sorted(rows.items())
                if status in (CheckStatus.CLEAN, CheckStatus.FLAGGED)]
        TcpaNameSearch.objects.bulk_create(objs, update_conflicts=True, unique_fields=["phone", "name_key"],
                                           update_fields=["status", "reason", "source", "checked_at"])

    @staticmethod
    def _log(ctx, kind, numbers, started, *, success, meta=None, error=None, job_key=""):
        info = meta or {}
        TcpaApiCall.objects.create(
            branch_id=ctx.branch_id, job_id=ctx.job_id, user_id=ctx.user_id, kind=kind, numbers_sent=numbers,
            attempts=(error.attempts if error else info.get("attempts")) or 1,
            http_status=error.http_status if error else info.get("http_status"),
            server=(error.server if error else info.get("server")) or "main",
            duration_ms=int((time.monotonic() - started) * 1000), success=success, job_key=job_key,
            error=str(error)[:255] if error else "",
        )
