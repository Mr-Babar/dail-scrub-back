"""BLA app: rule, API client, saved answers (7 days / forever), Data Bank (option A), usage."""
import datetime as dt
import json
import os
import re
from unittest import mock

import requests
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.bla import services
from apps.bla.client import BlaApiError, BlaClient
from apps.audit.models import AuditAction, AuditLog
from apps.bla.models import COMPANY_SCOPE, BlaApiCall, BlaBankCounter, BlaBranchNumber, BlaDataBank, BlaExport, BlaFlaggedNumber
from apps.rbac.models import RolePermission
from apps.bla.rules import classify
from apps.bla.tasks import maintain_partitions
from apps.scrub.tests.helpers import ScrubTestCase, csv_upload


@override_settings(BLA_CLEAN_CODES=["federal-dnc"])
class RuleTests(SimpleTestCase):
    def test_rule(self):
        self.assertEqual(classify("1", set(), {}), (1, None))
        self.assertEqual(classify("1", set(), {"1": "federal-dnc"}), (1, "federal-dnc"))
        self.assertEqual(classify("1", set(), {"1": "Federal-DNC"}), (1, "Federal-DNC"))
        self.assertEqual(classify("1", set(), {"1": "litigator"}), (2, "litigator"))
        # old project logic: the reason decides, the "supression" list does not
        self.assertEqual(classify("1", {"1"}, {}), (1, None))  # empty reason -> good
        self.assertEqual(classify("1", {"1"}, {"1": ""}), (1, None))
        self.assertEqual(classify("1", {"1"}, {"1": "litigator"}), (2, "litigator"))
        # several reasons in one text (real value seen: "florida-dnc,federal-dnc")
        self.assertEqual(classify("1", {"1"}, {"1": "florida-dnc,federal-dnc"}), (2, "florida-dnc,federal-dnc"))
        self.assertEqual(classify("1", set(), {"1": "federal-dnc, federal-dnc"}), (1, "federal-dnc, federal-dnc"))
        self.assertEqual(classify("1", set(), {"1": ["federal-dnc", "litigator"]}), (2, "federal-dnc,litigator"))

    def test_real_answer_federal_dnc_in_supression_list_is_clean(self):
        """Live BLA answer (2026-12-04, 2012325005): EVERY matched number is in "supression",
        also federal-dnc only ones. The reason decides -> clean (decision 1)."""
        from apps.bla.client import BlaClient

        answer = BlaClient._parse(json.dumps({
            "status": "success", "numbers": 1, "count": 1, "phones": [],
            "supression": ["2012325005"], "wireless": [],
            "reasons": {"2012325005": "federal-dnc"},
            "carrier": {"2012325005": {"country": "US", "type": "WIRELESS"}},
        }), 200)
        self.assertEqual(classify("2012325005", answer.suppressed, answer.reasons), (1, "federal-dnc"))


def _resp(status=200, body=None, text=None, headers=None):
    r = mock.Mock(spec=requests.Response)
    r.status_code = status
    r.text = text if text is not None else json.dumps(body or {})
    r.headers = headers or {}
    return r


@override_settings(BLA_API_KEY="SECRET123", BLA_MAX_RETRIES=2, BLA_BULK_URL="https://bla.test/key/")
class ClientTests(SimpleTestCase):
    def client_with(self, *responses):
        session = mock.Mock()
        session.headers = {}
        session.post.side_effect = list(responses)
        return BlaClient(session=session), session

    @mock.patch("apps.bla.client.time.sleep")
    def test_real_sample_answer_with_api_spelling(self, _sleep):
        # exactly the old project's blacklist_response.txt, plus a suppressed number
        body = {"status": "success", "numbers": 2, "count": 2, "phones": ["2223330000", "2223330001"],
                "supression": ["2223330001"], "wireless": ["2223330000"], "reasons": {},
                "carrier": {"2223330000": {"country": "US"}}}
        client, session = self.client_with(_resp(body=body))
        answer = client.bulk_lookup(["2223330000", "2223330001"])
        self.assertEqual(answer.suppressed, {"2223330001"})
        self.assertEqual(answer.wireless, {"2223330000"})
        self.assertEqual(answer.carriers["2223330000"]["country"], "US")
        url = session.post.call_args.args[0]
        self.assertEqual(url, "https://bla.test/key/SECRET123")
        self.assertEqual(session.post.call_args.kwargs["json"], {"phones": ["2223330000", "2223330001"]})

    @mock.patch("apps.bla.client.time.sleep")
    def test_control_characters_are_recovered(self, _sleep):
        text = '{"status":"success","suppression":[],"reasons":{"5552220001":"liti\x01gator"}}'
        client, _ = self.client_with(_resp(text=text))
        self.assertEqual(client.bulk_lookup(["5552220001"]).reasons["5552220001"], "litigator")

    @mock.patch("apps.bla.client.time.sleep")
    def test_retries_then_success(self, sleep):
        ok = _resp(body={"status": "success"})
        client, session = self.client_with(_resp(503), requests.ConnectionError("x"), ok)
        answer = client.bulk_lookup(["5552220001"])
        self.assertEqual(answer.attempts, 3)
        self.assertEqual(session.post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @mock.patch("apps.bla.client.time.sleep")
    def test_gives_up_and_never_shows_the_key(self, _sleep):
        err = requests.ConnectionError("failed for https://bla.test/key/SECRET123")
        client, session = self.client_with(err, err, err)
        with self.assertRaises(BlaApiError) as ctx, self.assertLogs("apps.bla.client", "WARNING") as logs:
            client.bulk_lookup(["5552220001"])
        self.assertEqual(session.post.call_count, 3)
        self.assertNotIn("SECRET123", str(ctx.exception))
        self.assertNotIn("SECRET123", "\n".join(logs.output))

    def test_no_retry_on_client_error_and_bad_status(self):
        client, session = self.client_with(_resp(401, text="bad key SECRET123"))
        with self.assertRaises(BlaApiError) as ctx:
            client.bulk_lookup(["1"])
        self.assertEqual(session.post.call_count, 1)
        self.assertNotIn("SECRET123", str(ctx.exception))
        client, _ = self.client_with(_resp(body={"status": "error"}))
        with self.assertRaises(BlaApiError):
            client.bulk_lookup(["1"])

    @override_settings(BLA_API_KEY="")
    def test_missing_key(self):
        with self.assertRaises(BlaApiError):
            BlaClient(session=mock.Mock(headers={})).bulk_lookup(["1"])


class SavedAnswerTests(ScrubTestCase):
    def test_flagged_forever_clean_seven_days(self):
        self.bla.bad["5552220002"] = "litigator"
        self.run_file_job(["5552220001", "5552220002"], user=self.emp)
        self.assertEqual(self.bla.numbers_sent, 2)
        with connection.cursor() as cur:
            # pretend both answers are old: clean is 8 days old, flagged is 1 year old
            old = timezone.now() - dt.timedelta(days=8)
            cur.execute("DELETE FROM bla_cleannumber")
            cur.execute(
                "INSERT INTO bla_cleannumber (checked_on, phone, checked_at) VALUES (%s, 5552220001, %s)",
                [timezone.localdate(old), old],
            )
            cur.execute("UPDATE bla_flaggednumber SET checked_at = now() - interval '365 days'")
        self.run_file_job(["5552220001", "5552220002"], user=self.emp)
        self.assertEqual(self.bla.calls[-1], ["5552220001"])  # only the expired clean number re-checked

    def test_api_call_log(self):
        self.run_file_job(["5552220001", "5552220002", "5552220003"], user=self.emp)
        calls = list(BlaApiCall.objects.order_by("id"))
        self.assertEqual([c.numbers_sent for c in calls], [2, 1])  # BLA_BATCH_SIZE=2
        self.assertTrue(all(c.success and c.branch_id == self.lahore.pk for c in calls))

    def test_partition_maintenance(self):
        from apps.common.partitions import day_partitions

        maintain_partitions()
        days = [d for _, d in day_partitions("bla_cleannumber")]
        self.assertGreaterEqual(min(days), timezone.localdate() - dt.timedelta(days=8))
        self.assertIn(timezone.localdate() + dt.timedelta(days=7), days)


class DataBankTests(ScrubTestCase):
    def counters(self, scope):
        return {
            (c.area_code, c.status): c.total
            for c in BlaBankCounter.objects.filter(scope_id=scope) if c.total
        }

    def bank(self, user, **params):
        self.as_user(user)
        return self.client.get("/api/v1/bla/bank/", params).data

    def test_combined_bank_each_branch_sees_own_numbers(self):
        self.bla.bad["5552220002"] = "litigator"
        self.run_file_job(["5552220001", "5552220002"], user=self.emp)
        self.run_file_job(["5552220002", "6662220003"], user=self.karachi_emp)

        self.assertEqual(BlaDataBank.objects.count(), 3)  # each number saved ONCE
        lahore = self.bank(self.emp)["results"]
        karachi = self.bank(self.karachi_emp)["results"]
        self.assertEqual([r["phone"] for r in lahore], ["5552220001", "5552220002"])
        self.assertEqual([r["phone"] for r in karachi], ["5552220002", "6662220003"])
        self.assertEqual(lahore[1]["reason"], "litigator")
        everything = self.bank(self.admin)["results"]
        self.assertEqual(len(everything), 3)
        only_karachi = self.bank(self.admin, branch=str(self.karachi.pk))["results"]
        self.assertEqual(len(only_karachi), 2)
        # an employee cannot ask for another branch: the parameter is ignored
        self.assertEqual(len(self.bank(self.emp, branch=str(self.karachi.pk))["results"]), 2)

    def test_option_a_latest_status_for_every_branch(self):
        self.run_file_job(["5552220001"], user=self.emp)  # Lahore: good
        self.assertEqual(self.counters(self.lahore.pk), {(555, 1): 1})
        # 8 days later the good number expired, Karachi checks it again and now it is bad
        with connection.cursor() as cur:
            cur.execute("DELETE FROM bla_cleannumber")
        self.bla.bad["5552220001"] = "litigator"
        self.run_file_job(["5552220001"], user=self.karachi_emp)

        self.assertEqual(self.bank(self.emp)["results"][0]["status"], "flagged")  # Lahore sees latest
        self.assertEqual(self.counters(self.lahore.pk), {(555, 2): 1})
        self.assertEqual(self.counters(self.karachi.pk), {(555, 2): 1})
        self.assertEqual(self.counters(COMPANY_SCOPE), {(555, 2): 1})
        row = BlaDataBank.objects.get(phone=5552220001)
        self.assertEqual((row.status, row.times_checked), (2, 2))
        self.assertEqual(
            sorted(BlaBranchNumber.objects.values_list("status", flat=True)), [2, 2]
        )

    def test_good_number_deleted_after_7_days_but_bank_keeps_it(self):
        self.run_file_job(["5552220001"], user=self.emp)
        with connection.cursor() as cur:
            cur.execute("DELETE FROM bla_cleannumber")  # = day partition dropped
        self.assertEqual(self.bank(self.emp)["results"][0]["phone"], "5552220001")

    def test_summary_area_codes_and_filters(self):
        self.bla.bad["5552220002"] = "litigator"
        self.run_file_job(["5552220001", "5552220002", "2125550000"], user=self.emp)
        self.as_user(self.emp)
        self.assertEqual(self.client.get("/api/v1/bla/bank/summary/").data,
                         {"total": 3, "clean": 2, "flagged": 1})
        self.assertEqual(self.client.get("/api/v1/bla/bank/summary/", {"area_code": "555"}).data,
                         {"total": 2, "clean": 1, "flagged": 1})
        areas = self.client.get("/api/v1/bla/area-codes/").data
        self.assertEqual([a["area_code"] for a in areas], ["212", "555"])
        self.assertEqual(len(self.bank(self.emp, status="flagged")["results"]), 1)
        self.assertEqual(len(self.bank(self.emp, area_code="212")["results"]), 1)
        self.assertEqual(len(self.bank(self.emp, search="55522200")["results"]), 2)
        self.assertEqual(self.client.get("/api/v1/bla/bank/", {"area_code": "55"}).status_code, 400)
        self.as_user(self.karachi_emp)
        self.assertEqual(self.client.get("/api/v1/bla/bank/summary/").data["total"], 0)

    def test_cursor_pagination(self):
        self.run_file_job([f"55522200{i:02d}" for i in range(7)], user=self.emp)
        page = self.bank(self.emp, limit=3)
        seen = [r["phone"] for r in page["results"]]
        while page["next_after"]:
            page = self.bank(self.emp, limit=3, after=page["next_after"])
            seen += [r["phone"] for r in page["results"]]
        self.assertEqual(seen, [f"55522200{i:02d}" for i in range(7)])

    def test_bank_page_needs_permission(self):
        self.as_user(self.no_feature)  # no bla.bank.view
        self.assertEqual(self.client.get("/api/v1/bla/bank/").status_code, 403)

    def test_usage_only_with_permission(self):
        self.run_file_job(["5552220001", "5552220002", "5552220003"], user=self.emp)
        self.as_user(self.emp)
        self.assertEqual(self.client.get("/api/v1/bla/usage/").status_code, 403)
        self.as_user(self.admin)
        data = self.client.get("/api/v1/bla/usage/").data
        self.assertEqual(data["totals"], {"calls": 2, "numbers_sent": 3, "failed_calls": 0})

    def test_bank_list_query_count_is_constant(self):
        self.run_file_job([f"55522200{i:02d}" for i in range(9)], user=self.emp)
        self.as_user(self.emp)
        self.client.get("/api/v1/bla/bank/", {"limit": 2})  # warm the code caches
        with self.assertNumQueries(self._queries_for(2)):
            self.client.get("/api/v1/bla/bank/", {"limit": 2})
        with self.assertNumQueries(self._queries_for(9)):
            self.client.get("/api/v1/bla/bank/", {"limit": 9})

    def _queries_for(self, _limit):
        # auth user + RBAC permissions + savepoints + the ONE page query: never per row
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/api/v1/bla/bank/", {"limit": 1})
        return len(ctx.captured_queries)


class BankQueryPlanTests(ScrubTestCase):
    def _plan(self, sql, args):
        with connection.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("EXPLAIN " + sql, args)
            return "\n".join(r[0] for r in cur.fetchall())

    def test_big_table_queries_use_indexes(self):
        branch = str(self.lahore.pk)
        plans = [
            self._plan("SELECT phone FROM bla_flaggednumber WHERE phone = ANY(%s)", [[5552220001, 5552220002]]),
            self._plan(  # the real Data Bank page query
                services._branch_page_sql(" AND status = %s"), [branch, 5550000000, 5559999999, 2, 50],
            ),
            self._plan("SELECT branch_id FROM bla_branchnumber WHERE phone = ANY(%s)", [[5552220001]]),
            self._plan(
                "SELECT phone FROM bla_cleannumber WHERE phone = ANY(%s) AND checked_on >= %s",
                [[5552220001], timezone.localdate() - dt.timedelta(days=7)],
            ),
        ]
        # never walk / hash the whole company Data Bank: one primary-key lookup per row of the page
        self.assertIn("Nested Loop", plans[1])
        self.assertNotIn("Merge Join", plans[1])
        self.assertNotIn("Hash Join", plans[1])
        for plan in plans:
            with self.subTest(plan=plan[:200]):
                self.assertIn("Index", plan)
                self.assertNotIn("Seq Scan", plan)
        # a single number touches ONE of the 32 parts
        one = self._plan("SELECT * FROM bla_databank WHERE phone = %s", [5552220001])
        self.assertEqual(len(set(re.findall("bla_databank_h[0-9]+", one))), 1)


class ExportTests(ScrubTestCase):
    """Data Bank CSV built in the background (eager Celery here)."""

    URL = "/api/v1/bla/bank/exports/"

    def setUp(self):
        super().setUp()
        self.bla.bad["2125550000"] = "litigator"
        self.run_file_job(["5552220001", "2125550000", "3105550000"], user=self.emp)
        self.as_user(self.emp)

    def export(self, **body):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(self.URL, body, format="json")
        if res.status_code != 202:
            return res
        return self.client.get(f"{self.URL}{res.data['id']}/")

    def download(self, export_id):
        link = self.client.post(f"{self.URL}{export_id}/download-link/")
        assert link.status_code == 200, link.data
        return self.fetch(link.data["url"])

    def test_export_built_in_background_and_downloaded(self):
        res = self.export(area_codes=["310", "212"])
        data = res.data
        self.assertEqual((data["state"], data["total_rows"], data["written_rows"], data["progress"]),
                         ("completed", 2, 2, 100))
        self.assertGreater(data["size_bytes"], 0)
        self.assertIsNotNone(data["expires_at"])
        _, rows = self.download(data["id"])
        self.assertEqual(rows[0][:4], ["phone", "status", "reason", "country"])
        self.assertEqual([r[:3] for r in rows[1:]], [["2125550000", "flagged", "litigator"],
                                                     ["3105550000", "clean", ""]])
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.BLA_BANK_EXPORTED, actor=self.emp).exists())

    def test_status_filter_and_whole_branch(self):
        self.assertEqual(self.export(status="flagged").data["written_rows"], 1)
        self.assertEqual(self.export().data["written_rows"], 3)

    def test_company_admin_whole_company(self):
        self.run_file_job(["6662220003"], user=self.karachi_emp)
        self.as_user(self.admin)
        self.assertEqual(self.export().data["written_rows"], 4)
        self.assertEqual(self.export(branch=str(self.karachi.pk)).data["written_rows"], 1)

    def test_exports_are_personal(self):
        export_id = self.export().data["id"]
        self.as_user(self.emp2)  # same branch, also allowed to download
        self.assertEqual(self.client.get(self.URL).data["count"], 0)
        self.assertEqual(self.client.get(f"{self.URL}{export_id}/").status_code, 404)
        self.assertEqual(self.client.post(f"{self.URL}{export_id}/download-link/").status_code, 404)

    def test_permission_and_validation(self):
        self.as_user(self.no_feature)
        self.assertEqual(self.client.post(self.URL, {}, format="json").status_code, 403)
        self.as_user(self.emp)
        self.assertEqual(self.client.post(self.URL, {"area_codes": ["31"]}, format="json").status_code, 400)

    def test_running_limit(self):
        with override_settings(BLA_EXPORT_MAX_RUNNING_PER_USER=1):
            first = self.client.post(self.URL, {}, format="json")  # on_commit not run: stays pending
            self.assertEqual(first.status_code, 202)
            second = self.client.post(self.URL, {}, format="json")
            self.assertEqual(second.status_code, 409)
            self.assertEqual(second.data["error"]["code"], "export_in_progress")

    def test_not_ready_and_failed_export_leaves_no_file(self):
        pending = self.client.post(self.URL, {}, format="json").data
        res = self.client.post(f"{self.URL}{pending['id']}/download-link/")
        self.assertEqual(res.data["error"]["code"], "export_not_ready")
        with mock.patch("apps.bla.services._bank_rows", side_effect=RuntimeError("db gone")):
            from apps.bla.exports import build_export

            build_export(pending["id"])
        export = BlaExport.objects.get(pk=pending["id"])
        self.assertEqual(export.state, "failed")
        self.assertFalse(export.file)
        import os

        leftovers = [f for _, _, files in os.walk(self.storage) for f in files if f.endswith(".part")]
        self.assertEqual(leftovers, [])

    def test_old_files_removed(self):
        from apps.bla.tasks import maintain_exports

        data = self.export().data
        export = BlaExport.objects.get(pk=data["id"])
        path = export.file.path
        BlaExport.objects.filter(pk=export.pk).update(finished_at=timezone.now() - dt.timedelta(days=8))
        maintain_exports()
        export.refresh_from_db()
        self.assertEqual(export.state, "expired")
        self.assertFalse(os.path.exists(path))
        res = self.client.post(f"{self.URL}{export.pk}/download-link/")
        self.assertEqual(res.status_code, 410)

    def test_stuck_export_fails(self):
        from apps.bla.tasks import maintain_exports

        pending = self.client.post(self.URL, {}, format="json").data
        BlaExport.objects.filter(pk=pending["id"]).update(created_at=timezone.now() - dt.timedelta(hours=1))
        maintain_exports()
        self.assertEqual(BlaExport.objects.get(pk=pending["id"]).state, "failed")

    def test_download_rechecks_permission(self):
        data = self.export().data
        link = self.client.post(f"{self.URL}{data['id']}/download-link/").data
        RolePermission.objects.filter(role__name="Scrubber", permission__code="bla.bank.download").delete()
        res, _ = self.fetch(link["url"])
        self.assertEqual(res.status_code, 403)


class RepairCleanCodesTests(ScrubTestCase):
    """repair_bla_clean_codes: numbers saved as bad only because of federal-dnc become good
    everywhere (saved answers, Data Bank + counters, job rows + job counts)."""

    def test_repair(self):
        from io import StringIO

        from django.core.management import call_command

        self.bla.clean_reasons["5552220001"] = "federal-dnc"
        self.bla.bad["5552220002"] = "litigator"
        job = self.run_file_job(["5552220001", "5552220002"], user=self.emp)
        self.assertEqual((job["clean_count"], job["flagged_count"]), (1, 1))

        # Re-create the broken state the old rule produced for 5552220001
        with connection.cursor() as cur:
            cur.execute("DELETE FROM bla_cleannumber WHERE phone = 5552220001 RETURNING reason_id, country_id")
            reason_id, country_id = cur.fetchone()
            cur.execute("INSERT INTO bla_flaggednumber (phone, reason_id, country_id, is_wireless, checked_at) "
                        "VALUES (5552220001, %s, %s, false, now())", [reason_id, country_id])
            cur.execute("UPDATE bla_databank SET status = 2 WHERE phone = 5552220001")
            cur.execute("UPDATE bla_branchnumber SET status = 2 WHERE phone = 5552220001")
            cur.execute("UPDATE bla_bankcounter SET total = total + 1 WHERE status = 2 AND area_code = 555")
            cur.execute("UPDATE bla_bankcounter SET total = total - 1 WHERE status = 1 AND area_code = 555")
            cur.execute("UPDATE scrub_jobnumber SET bla_status = 2, final_status = 2 WHERE phone = 5552220001")
            cur.execute("UPDATE scrub_scrubjob SET clean_count = 0, flagged_count = 2 WHERE id = %s", [job["id"]])

        out = StringIO()
        call_command("repair_bla_clean_codes", "--dry-run", stdout=out)
        self.assertIn("DRY RUN", out.getvalue())
        self.assertTrue(BlaDataBank.objects.filter(phone=5552220001, status=2).exists())  # nothing changed

        call_command("repair_bla_clean_codes", stdout=StringIO())
        self.assertFalse(BlaFlaggedNumber.objects.filter(phone=5552220001).exists())
        with connection.cursor() as cur:
            cur.execute("SELECT count(*) FROM bla_cleannumber WHERE phone = 5552220001")
            self.assertEqual(cur.fetchone()[0], 1)
        self.assertEqual(BlaDataBank.objects.get(phone=5552220001).status, 1)
        self.assertEqual(BlaBranchNumber.objects.get(phone=5552220001).status, 1)
        self.assertTrue(BlaFlaggedNumber.objects.filter(phone=5552220002).exists())  # real bad stays bad
        self.as_user(self.emp)
        self.assertEqual(self.client.get("/api/v1/bla/bank/summary/").data, {"total": 2, "clean": 1, "flagged": 1})
        job = self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").data
        self.assertEqual((job["clean_count"], job["flagged_count"]), (1, 1))
        _, rows = self.download(job["id"], "clean")
        self.assertEqual([r[0] for r in rows[1:]], ["5552220001"])

        out = StringIO()
        call_command("repair_bla_clean_codes", stdout=out)  # safe to run again: nothing left
        self.assertIn("saved answers        0", out.getvalue())


class ChunkingTests(ScrubTestCase):
    """Big-call mode (like the old project): one API call per part, parts by file size.
    Saved numbers are never re-sent; the database is still read and written in batches."""

    def setUp(self):
        super().setUp()
        # the real sizes (the shared test setup uses tiny ones; this must come AFTER it)
        sizes = override_settings(SCRUB_BATCH_SIZE=5000, SCRUB_PARTS_DEFAULT=2,
                                  SCRUB_PARTS_TIERS=[(500_000, 3)])
        sizes.enable()
        self.addCleanup(sizes.disable)

    def test_parts_by_file_size(self):
        from apps.scrub.pipeline import parts_for

        # up to 500,000 -> 2 parts (2 API calls), more than 500,000 -> 3
        cases = {1: 1, 2: 2, 30_000: 2, 100_001: 2, 200_001: 2, 500_000: 2, 500_001: 3, 1_000_000: 3}
        for valid, parts in cases.items():
            with self.subTest(valid=valid):
                self.assertEqual(parts_for(valid), parts)

    def test_30k_file_10k_from_database_20k_from_api(self):
        known = [f"{5550000000 + i}" for i in range(10_000)]
        new = [f"{5560000000 + i}" for i in range(20_000)]
        for p in known[:2_000] + new[:3_000]:
            self.bla.bad[p] = "florida-dnc"  # some bad numbers on both sides

        # 1. first file: the 10,000 "known" numbers are checked and saved
        self.run_file_job(["phone", *known], user=self.emp)
        self.bla.calls.clear()

        # 2. second file: the same 10,000 + 20,000 new, mixed order
        mixed = [x for pair in zip(new[:10_000], known) for x in pair] + new[10_000:]
        sql = []  # every SQL statement of the second job (a hook: no 9,000-query limit)

        def record(execute, query, params, many, context):
            sql.append(query)
            return execute(query, params, many, context)

        with connection.execute_wrapper(record):
            job = self.run_file_job(["phone", *mixed], user=self.emp)

        sent = [p for call in self.bla.calls for p in call]
        self.assertEqual(len(sent), 20_000)                     # only the new ones
        self.assertEqual(set(sent), set(new))
        self.assertFalse(set(sent) & set(known))                # NOT ONE saved number re-sent
        self.assertEqual(len(self.bla.calls), 2)                # 30,000 numbers -> 2 parts -> 2 calls
        self.assertEqual([len(c) for c in self.bla.calls], [10_000, 10_000])  # only NEW numbers, split equally

        self.as_user(self.admin)
        data = self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").data
        self.assertEqual((data["valid_count"], data["processed_count"]), (30_000, 30_000))
        self.assertEqual((data["from_cache_count"], data["from_api_count"]), (10_000, 20_000))
        self.assertEqual((data["flagged_count"], data["clean_count"]), (5_000, 25_000))

        lookups = sum(1 for q in sql if "FROM bla_flaggednumber WHERE phone = ANY" in q)
        job_updates = sum(1 for q in sql if q.startswith("UPDATE scrub_jobnumber"))
        print(f"  30k test: API calls={len(self.bla.calls)} per call={[len(c) for c in self.bla.calls]} "
              f"numbers sent={len(sent)} db lookups={lookups} bulk result writes={job_updates} total SQL={len(sql)}")
        self.assertLessEqual(job_updates, 16)     # batches of 5,000: never one statement per number
        self.assertLessEqual(lookups, 24)
        self.assertLess(len(sql), 400)            # 30,000 numbers in a few hundred statements

    def test_odd_count_still_two_equal_calls(self):
        """20,001 numbers to send -> 10,001 + 10,000: never a 3rd small call (old project: 3)."""
        self.run_file_job(["phone", *[f"{5580000000 + i}" for i in range(20_001)]], user=self.emp)
        self.assertEqual(sorted(len(c) for c in self.bla.calls), [10_000, 10_001])

    def test_everything_saved_means_no_api_call(self):
        numbers = [f"{5590000000 + i}" for i in range(500)]
        self.run_file_job(["phone", *numbers], user=self.emp)
        self.bla.calls.clear()
        job = self.run_file_job(["phone", *numbers], user=self.emp)
        self.assertEqual(self.bla.calls, [])
        self.assertEqual((job["status"], job["processed_count"]), ("completed", 500))

    def test_crash_after_big_call_never_pays_twice(self):
        from apps.scrub import pipeline

        self.as_user(self.emp)
        up = self.upload(csv_upload([f"{5570000000 + i}" for i in range(50)]))
        job_id = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                          "features": ["bla"]}, format="json").data["id"]
        parts = pipeline.clean_job(job_id)  # on_commit not run: we drive the steps by hand
        low, high = parts[0][1], parts[0][2]
        with mock.patch.object(pipeline, "_save_batch", side_effect=RuntimeError("worker died")):
            with self.assertRaises(RuntimeError):
                pipeline.check_shard(job_id, low, high)  # big call done + answers saved, then crash
        paid = sum(len(c) for c in self.bla.calls)
        self.assertGreater(paid, 0)
        pipeline.check_shard(job_id, low, high)  # Celery retries the part
        self.assertEqual(sum(len(c) for c in self.bla.calls), paid)  # nothing paid again
