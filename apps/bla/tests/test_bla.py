"""BLA app: rule, API client, saved answers (7 days / forever), Data Bank (option A), usage."""
import datetime as dt
import json
import re
from unittest import mock

import requests
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.bla import services
from apps.bla.client import BlaApiError, BlaClient
from apps.bla.models import COMPANY_SCOPE, BlaApiCall, BlaBankCounter, BlaBranchNumber, BlaDataBank
from apps.bla.rules import classify
from apps.bla.tasks import maintain_partitions
from apps.scrub.tests.helpers import ScrubTestCase


@override_settings(BLA_CLEAN_CODES=["federal-dnc"])
class RuleTests(SimpleTestCase):
    def test_rule(self):
        self.assertEqual(classify("1", set(), {}), (1, None))
        self.assertEqual(classify("1", set(), {"1": "federal-dnc"}), (1, "federal-dnc"))
        self.assertEqual(classify("1", set(), {"1": "Federal-DNC"}), (1, "Federal-DNC"))
        self.assertEqual(classify("1", set(), {"1": "litigator"}), (2, "litigator"))
        self.assertEqual(classify("1", {"1"}, {}), (2, "suppressed"))
        self.assertEqual(classify("1", {"1"}, {"1": "federal-dnc"}), (2, "federal-dnc"))
        self.assertEqual(classify("1", set(), {"1": ["federal-dnc", "litigator"]}), (2, "litigator"))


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

    def test_export_with_area_codes_and_permissions(self):
        self.run_file_job(["5552220001", "2125550000", "3105550000"], user=self.emp)
        self.as_user(self.emp)
        link = self.client.post("/api/v1/bla/bank/download-link/", {"area_codes": ["310", "212"]},
                                format="json").data
        _, rows = self.fetch(link["url"])
        self.assertEqual(rows[0][:4], ["phone", "status", "reason", "country"])
        self.assertEqual([r[0] for r in rows[1:]], ["2125550000", "3105550000"])
        bad = self.client.post("/api/v1/bla/bank/download-link/", {"area_codes": ["31"]}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.as_user(self.no_feature)  # no bla.bank.view / download
        self.assertEqual(self.client.get("/api/v1/bla/bank/").status_code, 403)
        self.assertEqual(self.client.post("/api/v1/bla/bank/download-link/", {}, format="json").status_code, 403)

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
