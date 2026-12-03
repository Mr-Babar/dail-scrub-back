import io
import shutil
import tempfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import override_settings
from PIL import Image
from rest_framework.test import APITestCase

from apps.accounts.models import Position
from apps.accounts.tests.factories import make_branch, make_user
from apps.audit.models import AuditAction, AuditLog
from apps.company import services
from apps.company.models import CompanySettings

URL = "/api/v1/company/settings/"
CONFIG = "/api/v1/config/"


def image_upload(name="logo.png", size=(300, 120), fmt="PNG", color=(200, 30, 30, 255)):
    buf = io.BytesIO()
    mode = "RGBA" if fmt == "PNG" else "RGB"
    Image.new(mode, size, color[: len(mode)]).save(buf, format=fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=f"image/{fmt.lower()}")


@override_settings(COMPANY_NAME="Mars BPO")
class CompanySettingsTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.storage = tempfile.mkdtemp(prefix="company-test-")
        self.addCleanup(shutil.rmtree, self.storage, ignore_errors=True)
        override = override_settings(SCRUB_STORAGE_ROOT=self.storage)
        override.enable()
        self.addCleanup(override.disable)
        self.admin = make_user("admin@x.com", position=Position.COMPANY_ADMIN)
        self.head = make_user("head@x.com", position=Position.BRANCH_HEAD, branch=make_branch("Lahore"))

    def patch(self, data, fmt="multipart"):
        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(URL, data, format=fmt)

    # ------------------------------------------------------------------ public config
    def test_defaults_from_env_without_login(self):
        res = self.client.get(CONFIG)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["company_name"], "Mars BPO")
        self.assertEqual(res.data["primary_color"], "#3f68eb")
        self.assertIsNone(res.data["logo_url"])
        etag = res["ETag"]
        self.assertEqual(self.client.get(CONFIG, HTTP_IF_NONE_MATCH=etag).status_code, 304)

    # ------------------------------------------------------------------ permission
    def test_only_company_admin(self):
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self.client.patch(URL, {"name": "X"}, format="json").status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(URL).status_code, 401)

    # ------------------------------------------------------------------ name + color
    def test_change_name_and_color_audited_and_live(self):
        before = self.client.get(CONFIG)["ETag"]
        res = self.patch({"name": "  Mars   BPO  Ltd ", "primary_color": "#1D4ED8"}, fmt="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["name"], res.data["primary_color"]), ("Mars BPO Ltd", "#1d4ed8"))
        config = self.client.get(CONFIG)
        self.assertEqual(config.data["company_name"], "Mars BPO Ltd")  # cache refreshed
        self.assertNotEqual(config["ETag"], before)
        log = AuditLog.objects.get(action=AuditAction.COMPANY_SETTINGS_UPDATED)
        self.assertEqual(log.changes["name"], {"from": "Mars BPO", "to": "Mars BPO Ltd"})

    def test_color_rules(self):
        self.assertEqual(self.patch({"primary_color": "blue"}, fmt="json").status_code, 400)
        res = self.patch({"primary_color": "#ffff00"}, fmt="json")  # yellow: white text unreadable
        self.assertIn("too light", res.data["error"]["details"]["primary_color"][0])
        self.assertEqual(self.patch({"name": "   "}, fmt="json").status_code, 400)

    def test_database_keeps_one_row_and_valid_color(self):
        CompanySettings.objects.create(name="A")
        with self.assertRaises(IntegrityError), transaction.atomic():
            CompanySettings.objects.create(id=2, name="B")
        with self.assertRaises(IntegrityError), transaction.atomic():
            CompanySettings.objects.filter(pk=1).update(primary_color="red")

    # ------------------------------------------------------------------ images
    def test_logo_is_redrawn_resized_and_makes_favicon(self):
        res = self.patch({"logo": image_upload(size=(1200, 400), fmt="JPEG", name="logo.jpg")})
        self.assertEqual(res.status_code, 200, res.data)
        row = CompanySettings.objects.get()
        with row.logo.open("rb") as fh:
            logo = Image.open(fh)
            self.assertEqual((logo.format, logo.size), ("PNG", (512, 171)))  # re-encoded, fits 512
        with row.favicon.open("rb") as fh:
            self.assertEqual(Image.open(fh).size, (64, 64))  # made from the logo
        self.assertFalse(row.favicon_is_custom)

        config = self.client.get(CONFIG).data
        logo_res = self.client.get(config["logo_url"])
        self.assertEqual(logo_res["Content-Type"], "image/png")
        self.assertIn("immutable", logo_res["Cache-Control"])
        self.assertEqual(logo_res["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.client.get(config["favicon_url"]).status_code, 200)

    def test_custom_favicon_then_remove(self):
        self.patch({"logo": image_upload()})
        auto = CompanySettings.objects.get().favicon.name
        self.patch({"favicon": image_upload(name="icon.png", size=(32, 32))})
        row = CompanySettings.objects.get()
        self.assertTrue(row.favicon_is_custom)
        self.assertFalse(row.favicon.storage.exists(auto))  # replaced file deleted
        self.patch({"logo": image_upload(color=(0, 0, 200, 255))})  # custom favicon is kept
        self.assertEqual(CompanySettings.objects.get().favicon.name, row.favicon.name)
        self.patch({"remove_favicon": "true"})
        row = CompanySettings.objects.get()
        self.assertFalse(row.favicon_is_custom)
        self.assertTrue(row.favicon)  # back to the one made from the logo

    def test_remove_logo(self):
        self.patch({"logo": image_upload()})
        logo = CompanySettings.objects.get().logo.name
        self.patch({"remove_logo": "true"})
        row = CompanySettings.objects.get()
        self.assertFalse(row.logo)
        self.assertFalse(row.favicon)
        self.assertFalse(row.logo.storage.exists(logo))
        self.assertIsNone(self.client.get(CONFIG).data["logo_url"])
        self.assertEqual(self.client.get("/api/v1/config/logo/").status_code, 404)

    def test_bad_images_rejected(self):
        bad = [
            SimpleUploadedFile("logo.png", b"<svg onload='alert(1)'></svg>", content_type="image/png"),
            SimpleUploadedFile("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", content_type="image/svg+xml"),
            image_upload(fmt="GIF", name="logo.gif"),
            image_upload(size=(8, 8)),
            SimpleUploadedFile("big.png", b"x" * (1024 * 1024 + 1), content_type="image/png"),
        ]
        for upload in bad:
            with self.subTest(name=upload.name):
                res = self.patch({"logo": upload})
                self.assertEqual(res.status_code, 400)
                self.assertIn("logo", res.data["error"]["details"])
        self.assertFalse(CompanySettings.objects.filter(logo__gt="").exists())

    def test_decompression_bomb_rejected(self):
        buf = io.BytesIO()
        Image.new("1", (6000, 6000)).save(buf, format="PNG")  # tiny file, 36 megapixels
        res = self.patch({"logo": SimpleUploadedFile("bomb.png", buf.getvalue())})
        self.assertEqual(res.status_code, 400)

    def test_contrast_math(self):
        self.assertGreaterEqual(services.contrast_with_white("#4442ff"), 4.5)
        self.assertLess(services.contrast_with_white("#ffff00"), 4.5)

    def test_admin_header_uses_saved_name(self):
        self.patch({"name": "Mars BPO"}, fmt="json")
        self.client.force_login(make_user("su@x.com", position=Position.COMPANY_ADMIN, is_superuser=True,
                                          is_staff=True))
        self.assertContains(self.client.get("/admin/"), "Mars BPO administration")
