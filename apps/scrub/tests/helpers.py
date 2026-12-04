"""Shared test setup: fake BLA API (no paid calls ever), eager Celery, temp file storage."""
import io
import shutil
import tempfile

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

BH, EMP = Position.BRANCH_HEAD, Position.EMPLOYEE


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
        partitions.forget_known_partitions()
        self.storage = tempfile.mkdtemp(prefix="scrub-test-")
        self.addCleanup(shutil.rmtree, self.storage, ignore_errors=True)
        settings_override = override_settings(
            SCRUB_STORAGE_ROOT=self.storage, BLA_API_KEY="test-secret-key", SCRUB_BATCH_SIZE=3,
            BLA_BATCH_SIZE=2, SCRUB_PARTS_DEFAULT=2,
            # Celery reads Django settings live: tasks run immediately, errors are raised.
            CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True,
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)

        self.bla = FakeBlaClient()
        registry._instances["bla"] = BlaChecker(client=self.bla)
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
