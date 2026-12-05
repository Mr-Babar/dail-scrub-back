"""Shared test setup: fake BLA + TCPA APIs (no paid calls ever), eager Celery, temp file storage."""
import io
import shutil
import tempfile
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.accounts.models import Position
from apps.accounts.tests.factories import give_role, make_branch, make_role, make_user
from apps.bla import codes
from apps.bla.checker import BlaChecker
from apps.bla.client import BlaApiError, BulkAnswer
from apps.common import partitions
from apps.scrub import registry
from apps.tcpa import codes as tcpa_codes
from apps.tcpa.checker import TcpaChecker
from apps.tcpa.client import Answer, TcpaApiError, parse

BH, EMP = Position.BRANCH_HEAD, Position.EMPLOYEE
_META = {"http_status": 200, "attempts": 1, "server": "main"}


class FakeBlaClient:
    """Answers like the real bulk API. `bad` = {phone: reason code}, `suppressed` = phones."""

    def __init__(self):
        self.bad: dict[str, str] = {}
        self.clean_reasons: dict[str, str] = {}
        self.suppressed: set[str] = set()
        self.wireless: set[str] = set()
        self.calls: list[list[str]] = []
        self.fail = False

    @property
    def numbers_sent(self) -> int:
        return sum(len(c) for c in self.calls)

    def bulk_lookup(self, phones, timeout=None):
        self.calls.append(list(phones))
        if self.fail:
            raise BlaApiError("HTTP 503: down", http_status=503, attempts=4)
        reasons = {p: self.bad[p] for p in phones if p in self.bad}
        reasons.update({p: self.clean_reasons[p] for p in phones if p in self.clean_reasons})
        return BulkAnswer(
            suppressed={p for p in phones if p in self.suppressed},
            reasons=reasons,
            carriers={p: {"country": "US"} for p in phones},
            wireless={p for p in phones if p in self.wireless},
        )


class FakeTcpaClient:
    """Answers like the real TCPA Litigator API: the REAL answer shapes (checked 2026-12-05) go
    through the REAL parser. `codes` = {phone: status_array}; `extra` = more fields per phone.

    Queued jobs: `pending_polls` "in_queue" answers come before the result; `on_poll(key)` runs
    at every poll (tests use it to send the webhook or cancel the job while a part waits)."""

    def __init__(self):
        self.codes: dict[str, list[str]] = {}
        self.extra: dict[str, dict] = {}
        self.calls: list[tuple[str, list[str]]] = []  # (kind, phones) of every PAID request
        self.names: list[str] = []
        self.jobs: dict[str, list[str]] = {}
        self.polls: list[str] = []
        self.pending_polls = 0
        self.on_poll = None
        self.fail = False

    @property
    def numbers_sent(self) -> int:
        return sum(len(phones) for _, phones in self.calls)

    def _item(self, phone):
        codes = self.codes.get(phone, [])
        item = {"phone_number": phone, "clean": 0 if codes else 1, "is_bad_number": bool(codes)}
        if codes:
            item.update(status_array=list(codes), status=" | ".join(c.upper() for c in codes))
        item.update(self.extra.get(phone, {}))
        return item

    def _answer(self, phones, single=False):
        items = [self._item(p) for p in phones]
        body = {
            "results": items[0] if single else items,
            "match": {i["phone_number"]: {"status": i["status"]} for i in items if "status" in i},
            "clean": {i["phone_number"]: {"phone_number": i["phone_number"]} for i in items if i["clean"] == 1},
        }
        return Answer(parse(body), **_META)

    def _paid(self, kind, phones):
        self.calls.append((kind, list(phones)))
        if self.fail:
            raise TcpaApiError("HTTP 503", http_status=503, attempts=4)

    def single(self, phone, contact_name="", sub_user=""):
        self._paid("single", [phone])
        self.names.append(contact_name)
        return self._answer([phone], single=True)

    def small_list(self, phones, sub_user=""):
        self._paid("small_list", phones)
        return self._answer(phones)

    def submit(self, phones, sub_user=""):
        self._paid("submit", phones)
        key = f"job{len(self.jobs) + 1:04d}"
        self.jobs[key] = list(phones)
        return key, dict(_META)

    def result(self, job_key, numbers=0):
        self.polls.append(job_key)
        if self.on_poll is not None:
            self.on_poll(job_key)
        if self.pending_polls > 0:
            self.pending_polls -= 1
            return None, dict(_META)
        return self._answer(self.jobs[job_key]), dict(_META)


def csv_upload(lines, name="numbers.csv"):
    return SimpleUploadedFile(name, ("\n".join(lines) + "\n").encode("utf-8"), content_type="text/csv")


def xlsx_upload(rows, name="numbers.xlsx"):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile(name, buf.getvalue(),
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class ScrubTestCase(APITestCase):
    def setUp(self):
        cache.clear()
        codes.forget()
        tcpa_codes.forget()
        partitions.forget_known_partitions()
        self.storage = tempfile.mkdtemp(prefix="scrub-test-")
        self.addCleanup(shutil.rmtree, self.storage, ignore_errors=True)
        settings_override = override_settings(
            SCRUB_STORAGE_ROOT=self.storage, BLA_API_KEY="test-secret-key", SCRUB_BATCH_SIZE=3,
            BLA_BATCH_SIZE=2, SCRUB_PARTS_DEFAULT=2,
            TCPA_USERNAME="tcpa-test-user", TCPA_PASSWORD="tcpa-test-pass", TCPA_SMALL_LIST_MAX=4,
            TCPA_WEBHOOK_SECRET="", TCPA_POLL_SECONDS=0, TCPA_POLL_SECONDS_WITH_WEBHOOK=0,
            # Celery reads Django settings live: tasks run immediately, errors are raised.
            CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True,
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        no_wait = mock.patch("apps.tcpa.checker._TICK_SECONDS", 0)  # a waiting part never sleeps
        no_wait.start()
        self.addCleanup(no_wait.stop)

        self.bla = FakeBlaClient()
        registry._instances["bla"] = BlaChecker(client=self.bla)
        self.tcpa = FakeTcpaClient()
        registry._instances["tcpa"] = TcpaChecker(client=self.tcpa)
        self.addCleanup(registry._instances.clear)

        self.lahore = make_branch("Lahore")
        self.karachi = make_branch("Karachi")
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        scrubber_bh = make_role("BH scrubber", ["scrub.bla", "bla.bank.download"], position=BH)
        scrubber = make_role("Scrubber", ["scrub.bla", "bla.bank.view", "bla.bank.download"])
        self.head = make_user("head@x.com", position=BH, branch=self.lahore)
        give_role(self.head, scrubber_bh)
        self.emp = make_user("emp@x.com", branch=self.lahore)
        give_role(self.emp, scrubber)
        self.emp2 = make_user("emp2@x.com", branch=self.lahore)
        give_role(self.emp2, scrubber)
        self.karachi_emp = make_user("kemp@x.com", branch=self.karachi)
        give_role(self.karachi_emp, scrubber)
        self.no_feature = make_user("plain@x.com", branch=self.lahore)

    # ------------------------------------------------------------------ helpers
    def as_user(self, user):
        self.client.force_authenticate(user)

    def upload(self, upload, **extra):
        return self.client.post("/api/v1/scrub/files/", {"file": upload, **extra}, format="multipart")

    def run_file_job(self, lines, column=0, features=("bla",), user=None):
        """Upload + start + run the whole pipeline (eager Celery). Returns the job JSON."""
        if user is not None:
            self.as_user(user)
        res = self.upload(csv_upload(lines))
        assert res.status_code == 201, res.data
        with self.captureOnCommitCallbacks(execute=True):
            job = self.client.post(
                "/api/v1/scrub/jobs/",
                {"file": res.data["id"], "phone_column": column, "features": list(features)},
                format="json",
            )
        assert job.status_code == 202, job.data
        return self.client.get(f"/api/v1/scrub/jobs/{job.data['id']}/").data

    def single(self, phone, user=None, features=("bla",), **extra):
        if user is not None:
            self.as_user(user)
        return self.client.post(
            "/api/v1/scrub/single/", {"phone": phone, "features": list(features), **extra}, format="json"
        )

    def download(self, job_id, file_type):
        link = self.client.post(f"/api/v1/scrub/jobs/{job_id}/download-link/", {"type": file_type}, format="json")
        assert link.status_code == 200, link.data
        return self.fetch(link.data["url"])

    def fetch(self, url):
        res = self.client.get(url)
        if res.status_code != 200:
            return res, None
        body = b"".join(res.streaming_content).decode("utf-8")
        return res, [line.split(",") for line in body.strip().splitlines()]
