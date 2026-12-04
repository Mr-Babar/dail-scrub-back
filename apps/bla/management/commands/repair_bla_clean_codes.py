"""
Repair numbers that were saved as BAD only because of a CLEAN reason code (e.g. "federal-dnc").

Cause (fixed in apps/bla/rules.py on 2026-12-04): the old rule treated "in the supression
list" as bad, but Blacklist Alliance puts EVERY matched number there, also federal-dnc ones.

    python manage.py repair_bla_clean_codes --dry-run    # show what would change, change nothing
    python manage.py repair_bla_clean_codes              # repair (one transaction, safe to run again)

What is repaired:
  1. Saved answers: bad (forever) -> good (7 days, if checked in the last 7 days; older ones are
     simply removed so the next check asks the API again)
  2. Data Bank: status -> good for the company and every branch, counters moved
  3. Job results: BLA status + final status -> good, job counts moved
"""
import datetime as dt
from collections import Counter, defaultdict

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.utils import timezone

from apps.common.partitions import ensure_day_partition
from apps.scrub import registry
from apps.scrub.models import FinalStatus, ScrubJob
from apps.scrub.phone import AREA_SPAN
from apps.scrub.pipeline import final_status

from ...bank import _apply_counters
from ...checker import CLEAN_TABLE
from ...models import COMPANY_SCOPE, BankStatus
from ...rules import clean_codes

FLAGGED, CLEAN = int(BankStatus.FLAGGED), int(BankStatus.CLEAN)


class _DryRun(Exception):
    pass


class Command(BaseCommand):
    help = "Repair numbers saved as bad only because of a clean reason code (federal-dnc)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show what would change; change nothing.")

    def handle(self, *args, dry_run=False, **options):
        with connection.cursor() as cur:
            cur.execute("SELECT id, code FROM bla_blareason")
            ids = [pk for pk, code in cur.fetchall() if code.lower() in clean_codes()]
        if not ids:
            self.stdout.write("No clean reason codes saved yet: nothing to repair.")
            return
        # partitions for the last 7 days must exist before the transaction (DDL)
        today = timezone.localdate()
        for offset in range(settings.BLA_CLEAN_DAYS + 1):
            ensure_day_partition(CLEAN_TABLE, today - dt.timedelta(days=offset))

        report = {}
        try:
            with transaction.atomic():
                report["saved answers"] = self._saved_answers(ids)
                report["data bank numbers"], report["branch links"] = self._data_bank(ids)
                report["job numbers"], report["jobs"] = self._jobs(ids)
                if dry_run:
                    raise _DryRun()
        except _DryRun:
            pass

        title = "DRY RUN - nothing changed" if dry_run else "Repaired"
        self.stdout.write(self.style.WARNING(title) if dry_run else self.style.SUCCESS(title))
        for name, count in report.items():
            self.stdout.write(f"  {name:<20} {count}")

    # 1 ------------------------------------------------------------------ saved answers
    def _saved_answers(self, ids) -> int:
        cutoff = timezone.now() - dt.timedelta(days=settings.BLA_CLEAN_DAYS)
        with connection.cursor() as cur:
            cur.execute(
                "DELETE FROM bla_flaggednumber WHERE reason_id = ANY(%s) "
                "RETURNING phone, reason_id, country_id, is_wireless, checked_at",
                [ids],
            )
            rows = cur.fetchall()
            recent = [r for r in rows if r[4] > cutoff]
            if recent:
                cur.execute(
                    f"""
                    INSERT INTO {CLEAN_TABLE} (checked_on, phone, reason_id, country_id, is_wireless, checked_at)
                    SELECT (v.at AT TIME ZONE %s)::date, v.phone, v.r, v.c, v.w, v.at
                    FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::boolean[], %s::timestamptz[])
                         AS v(phone, r, c, w, at)
                    ON CONFLICT (phone, checked_on) DO NOTHING
                    """,
                    [settings.TIME_ZONE, [r[0] for r in recent], [r[1] for r in recent], [r[2] for r in recent],
                     [r[3] for r in recent], [r[4] for r in recent]],
                )
        return len(rows)

    # 2 ------------------------------------------------------------------ data bank
    def _data_bank(self, ids) -> tuple[int, int]:
        deltas: Counter = Counter()
        with connection.cursor() as cur:
            cur.execute(
                "UPDATE bla_databank SET status = %s WHERE status = %s AND reason_id = ANY(%s) RETURNING phone",
                [CLEAN, FLAGGED, ids],
            )
            phones = [p for (p,) in cur.fetchall()]
            for p in phones:
                deltas[(COMPANY_SCOPE, p // AREA_SPAN, FLAGGED)] -= 1
                deltas[(COMPANY_SCOPE, p // AREA_SPAN, CLEAN)] += 1
            links = []
            if phones:
                cur.execute(
                    "UPDATE bla_branchnumber SET status = %s WHERE phone = ANY(%s) AND status = %s "
                    "RETURNING branch_id, phone",
                    [CLEAN, phones, FLAGGED],
                )
                links = cur.fetchall()
                for branch_id, p in links:
                    deltas[(branch_id, p // AREA_SPAN, FLAGGED)] -= 1
                    deltas[(branch_id, p // AREA_SPAN, CLEAN)] += 1
            _apply_counters(cur, deltas)
        return len(phones), len(links)

    # 3 ------------------------------------------------------------------ job results
    def _jobs(self, ids) -> tuple[int, int]:
        with connection.cursor() as cur:
            cur.execute(
                "UPDATE scrub_jobnumber SET bla_status = %s "
                "WHERE bla_status = %s AND bla_reason_id = ANY(%s) "
                "RETURNING created_on, job_id, phone, final_status",
                [CLEAN, FLAGGED, ids],
            )
            changed = cur.fetchall()
        if not changed:
            return 0, 0

        features = dict(ScrubJob.objects.filter(pk__in={r[1] for r in changed}).values_list("pk", "features"))
        by_job = defaultdict(list)
        for created_on, job_id, phone, old_final in changed:
            by_job[(created_on, job_id)].append((phone, old_final))

        with connection.cursor() as cur:
            for (created_on, job_id), numbers in by_job.items():
                columns = [registry.FEATURES[c].status_column for c in features[job_id]]
                cur.execute(
                    f"SELECT phone, {', '.join(columns)} FROM scrub_jobnumber "
                    "WHERE created_on = %s AND job_id = %s AND phone = ANY(%s)",
                    [created_on, job_id, [p for p, _ in numbers]],
                )
                new_final = {row[0]: final_status(list(row[1:])) for row in cur.fetchall()}
                cur.execute(
                    "UPDATE scrub_jobnumber AS t SET final_status = v.f "
                    "FROM unnest(%s::bigint[], %s::smallint[]) AS v(phone, f) "
                    "WHERE t.created_on = %s AND t.job_id = %s AND t.phone = v.phone",
                    [list(new_final), list(new_final.values()), created_on, job_id],
                )
                moves = Counter()
                for phone, old in numbers:
                    if old != new_final[phone]:
                        moves[old] -= 1
                        moves[new_final[phone]] += 1
                cur.execute(
                    "UPDATE scrub_scrubjob SET clean_count = clean_count + %s, "
                    "flagged_count = flagged_count + %s, error_count = error_count + %s WHERE id = %s",
                    [moves[FinalStatus.CLEAN], moves[FinalStatus.FLAGGED], moves[FinalStatus.ERROR], job_id],
                )
        return len(changed), len(by_job)
