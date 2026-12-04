"""Scrub engine end to end (fake BLA API, eager Celery, real PostgreSQL partitions)."""
import datetime as dt

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from apps.audit.models import AuditAction, AuditLog
from apps.scrub import tasks
from apps.scrub.models import JobStatus, ScrubFile, ScrubJob

from .helpers import ScrubTestCase, csv_upload, xlsx_upload

LINES = [
    "name,phone",
    "Ali,(555) 222-0001",       # row 2 clean
    "Sara,+1 555 222 0002",     # row 3 flagged (litigator)
    "Dup,5552220001",           # row 4 duplicate of row 2
    "Empty,",                   # row 5 empty
    "Bad,555-ABC-0000",         # row 6 invalid
    "Short,55522",              # row 7 invalid
    "Fed,5552220003",           # row 8 federal-dnc -> clean
    "Sup,5552220004",           # row 9 florida-dnc -> flagged
]


class FileJobTests(ScrubTestCase):
    def setUp(self):
        super().setUp()
        self.bla.bad["5552220002"] = "prelitigation1"
        self.bla.clean_reasons["5552220003"] = "federal-dnc"
        self.bla.bad["5552220004"] = "florida-dnc"
        # like the real API: EVERY matched number is in the "supression" list (it must not decide)
        self.bla.suppressed.update({"5552220002", "5552220003", "5552220004"})

    def test_full_job_counts_and_results(self):
        job = self.run_file_job(LINES, column=1, user=self.emp)
        self.assertEqual(job["status"], JobStatus.COMPLETED)
        self.assertEqual(
            {k: job[k] for k in ("total_rows", "empty_count", "invalid_count", "duplicate_count",
                                 "valid_count", "processed_count", "clean_count", "flagged_count",
                                 "error_count")},
            {"total_rows": 8, "empty_count": 1, "invalid_count": 2, "duplicate_count": 1,
             "valid_count": 4, "processed_count": 4, "clean_count": 2, "flagged_count": 2,
             "error_count": 0},
        )
        self.assertEqual(job["progress"], 100)
        self.assertEqual(job["phone_column_name"], "phone")
        # batches of 2 numbers per paid call, 4 numbers -> exactly 4 numbers sent, no duplicates
        self.assertEqual(self.bla.numbers_sent, 4)

        res, rows = self.download(job["id"], "flagged")
        self.assertEqual(res["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(rows[0], ["phone", "final_status", "bla_status", "bla_reason", "bla_country"])
        self.assertEqual(rows[1:], [
            ["5552220002", "flagged", "flagged", "prelitigation1", "US"],
            ["5552220004", "flagged", "flagged", "florida-dnc", "US"],
        ])
        _, rows = self.download(job["id"], "clean")
        self.assertEqual([r[0] for r in rows[1:]], ["5552220001", "5552220003"])
        self.assertEqual(rows[2][3], "federal-dnc")  # federal-dnc counts as clean (decision 1)
        _, rows = self.download(job["id"], "invalid")
        self.assertEqual(rows[1:], [["6", "555-ABC-0000", "has_letters"], ["7", "55522", "too_short"]])
        _, rows = self.download(job["id"], "all")
        self.assertEqual(len(rows), 5)  # header + 4 numbers

    def test_database_first_no_second_api_call(self):
        self.run_file_job(LINES, column=1, user=self.emp)
        sent = self.bla.numbers_sent
        job = self.run_file_job(LINES, column=1, user=self.emp2)
        self.assertEqual(self.bla.numbers_sent, sent)  # zero new paid numbers
        self.assertEqual(job["clean_count"], 2)
        self.assertEqual(job["flagged_count"], 2)

    def test_cost_numbers_only_with_permission(self):
        job = self.run_file_job(LINES, column=1, user=self.emp)
        self.assertNotIn("from_api_count", job)
        self.assertNotIn("from_cache_count", job)
        self.as_user(self.admin)
        data = self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").data
        self.assertEqual((data["from_api_count"], data["from_cache_count"]), (4, 0))

    def test_xlsx_job(self):
        self.as_user(self.emp)
        res = self.upload(xlsx_upload([["Phone"], [5552220001], ["(555) 222-0002"], [None], ["x"]]))
        self.assertEqual(res.status_code, 201, res.data)
        with self.captureOnCommitCallbacks(execute=True):
            job = self.client.post("/api/v1/scrub/jobs/", {"file": res.data["id"], "phone_column": 0,
                                                            "features": ["bla"]}, format="json")
        job = self.client.get(f"/api/v1/scrub/jobs/{job.data['id']}/").data
        self.assertEqual((job["status"], job["valid_count"], job["flagged_count"], job["invalid_count"]),
                         ("completed", 2, 1, 1))

    def test_api_down_marks_errors_but_job_completes(self):
        self.bla.fail = True
        job = self.run_file_job(LINES, column=1, user=self.emp)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["error_count"], 4)
        _, rows = self.download(job["id"], "error")
        self.assertEqual(len(rows), 5)

    def test_no_valid_numbers_fails_with_message(self):
        job = self.run_file_job(["phone", "abc", "123"], user=self.emp)
        self.assertEqual(job["status"], "failed")
        self.assertIn("No valid numbers", job["error_message"])

    def test_upload_answer_and_audit(self):
        self.as_user(self.emp)
        res = self.upload(csv_upload(LINES))
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["columns"], ["name", "phone"])
        self.assertEqual(str(res.data["branch"]["id"]), str(self.lahore.pk))
        stored = ScrubFile.objects.get(pk=res.data["id"])
        self.assertNotIn("numbers", stored.file.name)  # random name, user's name only in DB
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/api/v1/scrub/jobs/", {"file": res.data["id"], "phone_column": 1,
                                                     "features": ["bla"]}, format="json")
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.SCRUB_JOB_STARTED, actor=self.emp).exists())


    def test_queue_down_fails_job_with_clear_message(self):
        from unittest import mock

        self.as_user(self.emp)
        up = self.upload(csv_upload(["5552220001"]))
        with mock.patch("apps.scrub.tasks.clean_job.delay", side_effect=ConnectionError("redis down")),                 self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                            "features": ["bla"]}, format="json")
        self.assertEqual(res.status_code, 202)
        job = ScrubJob.objects.get(pk=res.data["id"])
        self.assertEqual(job.status, "failed")
        self.assertIn("background service", job.error_message)


class PermissionAndIsolationTests(ScrubTestCase):
    def test_feature_permission_required(self):
        self.as_user(self.no_feature)
        self.assertEqual(self.upload(csv_upload(["5552220001"])).status_code, 403)
        res = self.single("5552220001")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error"]["code"], "feature_not_permitted")
        self.assertEqual(res.data["error"]["details"]["missing"], ["scrub.bla"])

    def test_unbuilt_feature(self):
        self.as_user(self.admin)
        res = self.single("5552220001", features=("bla", "voip"), branch=str(self.lahore.pk))
        self.assertEqual(res.data["error"]["code"], "feature_not_available")

    def test_no_feature_ticked_and_bad_column(self):
        self.as_user(self.emp)
        up = self.upload(csv_upload(["phone", "5552220001"]))
        res = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                        "features": []}, format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 5,
                                                        "features": ["bla"]}, format="json")
        self.assertIn("phone_column", res.data["error"]["details"])

    def test_branch_isolation(self):
        job = self.run_file_job(["5552220001"], user=self.emp)
        file_id = ScrubJob.objects.get(pk=job["id"]).file_id
        self.as_user(self.karachi_emp)
        self.assertEqual(self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").status_code, 404)
        self.assertEqual(self.client.get("/api/v1/scrub/jobs/").data["count"], 0)
        res = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "all"}, format="json")
        self.assertEqual(res.status_code, 404)
        res = self.client.post("/api/v1/scrub/jobs/", {"file": str(file_id), "phone_column": 0,
                                                        "features": ["bla"]}, format="json")
        self.assertEqual(res.status_code, 404)
        self.as_user(self.admin)
        self.assertEqual(self.client.get(f"/api/v1/scrub/jobs/?branch={self.karachi.pk}").data["count"], 0)
        self.assertEqual(self.client.get(f"/api/v1/scrub/jobs/?branch={self.lahore.pk}").data["count"], 1)

    def test_company_admin_must_choose_branch(self):
        self.as_user(self.admin)
        res = self.upload(csv_upload(["5552220001"]))
        self.assertIn("branch", res.data["error"]["details"])
        res = self.upload(csv_upload(["5552220001"]), branch=str(self.karachi.pk))
        self.assertEqual(str(res.data["branch"]["id"]), str(self.karachi.pk))

    def test_switched_off_branch(self):
        self.karachi.is_active = False
        self.karachi.save()
        self.as_user(self.admin)
        res = self.single("5552220001", branch=str(self.karachi.pk))
        self.assertEqual(res.status_code, 400)


class SingleSearchTests(ScrubTestCase):
    def test_single_api_then_database(self):
        self.bla.bad["5552220002"] = "litigator"
        res = self.single("(555) 222-0002", user=self.emp)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["result"]["phone"], "5552220002")
        self.assertEqual(res.data["result"]["final_status"], "flagged")
        self.assertEqual(res.data["result"]["checks"]["bla"]["reason"], "litigator")
        self.assertNotIn("from_database", res.data["result"]["checks"]["bla"])  # cost info hidden
        self.assertEqual(res.data["job"]["type"], "single")
        self.assertEqual(len(self.bla.calls), 1)
        res = self.single("5552220002", user=self.admin, branch=str(self.lahore.pk))
        self.assertTrue(res.data["result"]["checks"]["bla"]["from_database"])
        self.assertEqual(len(self.bla.calls), 1)  # database first: no second paid call

    def test_invalid_number(self):
        res = self.single("555-ABC", user=self.emp)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["error"]["code"], "invalid_phone")

    def test_api_down_is_503(self):
        self.bla.fail = True
        res = self.single("5552220001", user=self.emp)
        self.assertEqual(res.status_code, 503)
        job = ScrubJob.objects.get(type="single")
        self.assertEqual(job.error_count, 1)


class CancelDownloadTests(ScrubTestCase):
    def _pending_job(self, user):
        self.as_user(user)
        up = self.upload(csv_upload(["5552220001", "5552220002"]))
        res = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                        "features": ["bla"]}, format="json")
        return res.data["id"]  # on_commit not executed: stays pending

    def test_cancel_rules(self):
        job_id = self._pending_job(self.emp)
        self.as_user(self.emp2)  # same branch, not owner, not Branch Head
        self.assertEqual(self.client.post(f"/api/v1/scrub/jobs/{job_id}/cancel/").status_code, 403)
        self.as_user(self.head)
        res = self.client.post(f"/api/v1/scrub/jobs/{job_id}/cancel/")
        self.assertEqual(res.data["status"], "cancelled")
        self.assertEqual(self.client.post(f"/api/v1/scrub/jobs/{job_id}/cancel/").status_code, 409)
        # the worker picks it up later and does nothing
        tasks.clean_job(job_id)
        self.assertEqual(ScrubJob.objects.get(pk=job_id).status, "cancelled")
        self.assertEqual(self.bla.calls, [])

    def test_cancel_stops_between_batches(self):
        job_id = self._pending_job(self.emp)
        from apps.scrub import pipeline

        pipeline.clean_job(job_id)
        ScrubJob.objects.filter(pk=job_id).update(status=JobStatus.CANCELLED)
        self.assertFalse(pipeline.check_shard(job_id, 0, 9_999_999_999))
        self.assertEqual(self.bla.calls, [])

    def test_download_link_works_once_and_expires(self):
        job = self.run_file_job(["5552220001"], user=self.emp)
        link = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "all"},
                                format="json").data
        self.client.force_authenticate(None)  # a plain browser download, no token header
        res, rows = self.fetch(link["url"])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(rows[1][0], "5552220001")
        res, _ = self.fetch(link["url"])
        self.assertEqual(res.status_code, 410)
        self.as_user(self.emp)
        link = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "all"},
                                format="json").data
        cache.clear()  # = 60 seconds passed
        res, _ = self.fetch(link["url"])
        self.assertEqual(res.data["error"]["code"], "download_link_expired")

    def test_download_rechecks_access(self):
        job = self.run_file_job(["5552220001"], user=self.emp)
        link = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "all"},
                                format="json").data
        self.emp.is_deactivated = True
        self.emp.save()
        res, _ = self.fetch(link["url"])
        self.assertEqual(res.status_code, 410)

    def test_download_type_and_not_ready(self):
        job_id = self._pending_job(self.emp)
        res = self.client.post(f"/api/v1/scrub/jobs/{job_id}/download-link/", {"type": "all"}, format="json")
        self.assertEqual(res.data["error"]["code"], "results_not_ready")
        job = self.run_file_job(["5552220001"], user=self.emp)
        res = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "x"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_csv_injection_guard(self):
        from apps.scrub.downloads import safe_cell

        self.assertEqual(safe_cell("=HYPERLINK(1)"), "'=HYPERLINK(1)")
        self.assertEqual(safe_cell("@x"), "'@x")
        self.assertEqual(safe_cell("federal-dnc"), "federal-dnc")


class MaintenanceTests(ScrubTestCase):
    def test_stuck_jobs_failed(self):
        job_id = CancelDownloadTests._pending_job(self, self.emp)
        ScrubJob.objects.filter(pk=job_id).update(created_at=timezone.now() - dt.timedelta(hours=2))
        self.assertEqual(tasks.fail_stuck_jobs(), 1)
        job = ScrubJob.objects.get(pk=job_id)
        self.assertEqual(job.status, "failed")
        self.assertIn("worker", job.error_message)

    def test_old_files_deleted_and_results_expire(self):
        job = self.run_file_job(["5552220001"], user=self.emp)
        f = ScrubJob.objects.get(pk=job["id"]).file
        self.assertTrue(f.file.storage.exists(f.file.name))
        ScrubFile.objects.filter(pk=f.pk).update(created_at=timezone.now() - dt.timedelta(days=8))
        self.assertEqual(tasks.delete_old_files(), 1)
        f.refresh_from_db()
        self.assertIsNotNone(f.deleted_at)
        self.assertFalse(f.file.storage.exists(f.file.name))
        ScrubJob.objects.filter(pk=job["id"]).update(created_on=timezone.localdate() - dt.timedelta(days=8))
        data = self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").data
        self.assertFalse(data["results_available"])
        res = self.client.post(f"/api/v1/scrub/jobs/{job['id']}/download-link/", {"type": "all"}, format="json")
        self.assertEqual(res.status_code, 410)

    @override_settings(SCRUB_FILE_KEEP_DAYS=7)
    def test_partitions_created_and_old_ones_dropped(self):
        from apps.common.partitions import create_day_partitions, day_partitions

        old = timezone.localdate() - dt.timedelta(days=20)
        create_day_partitions("scrub_jobnumber", old, 1)
        tasks.maintain_partitions()
        days = [d for _, d in day_partitions("scrub_jobnumber")]
        self.assertNotIn(old, days)
        self.assertIn(timezone.localdate() + dt.timedelta(days=7), days)


class QueryPlanTests(ScrubTestCase):
    """The big-table queries must be ABLE to use an index (never a forced full scan)."""

    def _plan(self, sql, args):
        with connection.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("EXPLAIN " + sql, args)
            return "\n".join(r[0] for r in cur.fetchall())

    def test_job_number_queries_use_indexes(self):
        today = timezone.localdate()
        job_id = "00000000-0000-0000-0000-000000000001"
        batch = self._plan(
            "SELECT phone FROM scrub_jobnumber WHERE created_on = %s AND job_id = %s AND phone > %s "
            "AND phone <= %s AND final_status = 0 ORDER BY phone LIMIT 10",
            [today, job_id, 0, 9_999_999_999],
        )
        download = self._plan(
            "SELECT row_number FROM scrub_jobnumber WHERE created_on = %s AND job_id = %s "
            "AND final_status = 1 AND row_number > 0 ORDER BY row_number LIMIT 10",
            [today, job_id],
        )
        for plan in (batch, download):
            self.assertIn("Index", plan)
            self.assertNotIn("Seq Scan", plan)
            self.assertNotIn(f"p{(today - dt.timedelta(days=1)):%Y%m%d}", plan)  # one day partition only


class OwnJobsTests(ScrubTestCase):
    """Anyone who can scrub sees THEIR OWN jobs; `scrub.jobs.view` = the whole branch."""

    def setUp(self):
        super().setUp()
        from apps.accounts.tests.factories import give_role, make_role, make_user

        only_scrub = make_role("Only BLA", ["scrub.bla"])
        scrub_download = make_role("BLA + download", ["scrub.bla", "scrub.jobs.download"])
        # no standard role: nothing except what is given here
        self.ali = make_user("ali@x.com", branch=self.lahore, standard_role=False)
        give_role(self.ali, only_scrub)
        self.sara = make_user("sara@x.com", branch=self.lahore, standard_role=False)
        give_role(self.sara, scrub_download)
        self.nobody = make_user("nobody@x.com", branch=self.lahore, standard_role=False)

    def test_own_jobs_only_without_branch_permission(self):
        mine = self.run_file_job(["5552220001"], user=self.ali)
        other = self.run_file_job(["5552220002"], user=self.emp)  # emp has scrub.jobs.view
        self.as_user(self.ali)
        listed = self.client.get("/api/v1/scrub/jobs/").data
        self.assertEqual([j["id"] for j in listed["results"]], [mine["id"]])
        self.assertEqual(self.client.get(f"/api/v1/scrub/jobs/{mine['id']}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/scrub/jobs/{other['id']}/").status_code, 404)
        # emp (scrub.jobs.view) sees the whole branch
        self.as_user(self.emp)
        self.assertEqual(self.client.get("/api/v1/scrub/jobs/").data["count"], 2)

    def test_no_feature_no_branch_permission_is_403(self):
        self.as_user(self.nobody)
        res = self.client.get("/api/v1/scrub/jobs/")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["error"]["details"]["missing"], ["scrub.jobs.view"])

    def test_cancel_own_job(self):
        self.as_user(self.ali)
        up = self.upload(csv_upload(["5552220001"]))
        job = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                        "features": ["bla"]}, format="json").data
        self.assertTrue(job["can_cancel"])
        self.assertEqual(self.client.post(f"/api/v1/scrub/jobs/{job['id']}/cancel/").data["status"], "cancelled")

    def test_download_needs_download_permission(self):
        mine = self.run_file_job(["5552220001"], user=self.ali)
        res = self.client.post(f"/api/v1/scrub/jobs/{mine['id']}/download-link/", {"type": "all"}, format="json")
        self.assertEqual(res.status_code, 403)
        own = self.run_file_job(["5552220003"], user=self.sara)
        res, rows = self.download(own["id"], "all")
        self.assertEqual(rows[1][0], "5552220003")
        # Sara cannot download a coworker's job: she does not even see it
        res = self.client.post(f"/api/v1/scrub/jobs/{mine['id']}/download-link/", {"type": "all"}, format="json")
        self.assertEqual(res.status_code, 404)

    def test_cannot_start_job_on_coworkers_file(self):
        self.as_user(self.emp)
        up = self.upload(csv_upload(["5552220001"]))
        self.as_user(self.ali)
        res = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                        "features": ["bla"]}, format="json")
        self.assertEqual(res.status_code, 404)
