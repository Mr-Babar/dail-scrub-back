import io
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings

from apps.scrub.exceptions import InvalidFile
from apps.scrub.phone import RejectReason, area_range, clean_phone, format_phone, prefix_range
from apps.scrub.readers import inspect_upload

from .helpers import csv_upload, xlsx_upload


class CleaningRuleTests(SimpleTestCase):
    """Plan 02, section 5.2 - every example."""

    def test_plan_examples(self):
        cases = {
            "5551234567": 5551234567,
            "(555) 123-4567": 5551234567,
            "555.123.4567": 5551234567,
            "+1 555 123 4567": 5551234567,
            "15551234567": 5551234567,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_phone(raw).phone, expected)

    def test_invalid(self):
        self.assertEqual(clean_phone("555123456").reason, RejectReason.TOO_SHORT)
        self.assertEqual(clean_phone("555-ABC-4567").reason, RejectReason.HAS_LETTERS)
        self.assertEqual(clean_phone("255512345678").reason, RejectReason.TOO_LONG)  # 12 digits
        self.assertEqual(clean_phone("25551234567").reason, RejectReason.TOO_LONG)  # 11, not starting with 1
        self.assertEqual(clean_phone("---").reason, RejectReason.TOO_SHORT)
        self.assertEqual(clean_phone("５５５1234567").reason, RejectReason.HAS_LETTERS)  # non-ASCII digits

    def test_empty_and_excel_values(self):
        self.assertTrue(clean_phone("").empty)
        self.assertTrue(clean_phone("   ").empty)
        self.assertTrue(clean_phone(None).empty)
        self.assertEqual(clean_phone(5551234567).phone, 5551234567)
        self.assertEqual(clean_phone(5551234567.0).phone, 5551234567)
        self.assertEqual(clean_phone(555.5).reason, RejectReason.HAS_LETTERS)

    def test_leading_zero_kept_when_shown(self):
        self.assertEqual(format_phone(clean_phone("0123456789").phone), "0123456789")

    def test_ranges(self):
        self.assertEqual(prefix_range("555"), (5550000000, 5559999999))
        self.assertEqual(prefix_range("5551234567"), (5551234567, 5551234567))
        self.assertEqual(area_range(212), (2120000000, 2129999999))
        with self.assertRaises(ValueError):
            prefix_range("12a")


class ReaderTests(SimpleTestCase):
    def test_csv_with_header(self):
        info = inspect_upload(csv_upload(["name,phone", "Ali,5551234567", "Sara,(555) 222-3333"]))
        self.assertEqual(info.file_type, "csv")
        self.assertTrue(info.has_header)
        self.assertEqual(info.columns, ["name", "phone"])
        self.assertEqual(info.preview[0], ["Ali", "5551234567"])
        self.assertEqual(len(info.sha256), 64)

    def test_csv_without_header(self):
        info = inspect_upload(csv_upload(["5551234567,x", "5552223333,y"]))
        self.assertFalse(info.has_header)
        self.assertEqual(info.columns, ["Column 1", "Column 2"])
        self.assertEqual(len(info.preview), 2)

    def test_csv_other_encoding(self):
        data = "naam,phone\nJosé,5551234567\n".encode("latin-1")
        info = inspect_upload(SimpleUploadedFile("a.csv", data))
        self.assertEqual(info.preview[0][0], "José")

    def test_xlsx(self):
        info = inspect_upload(xlsx_upload([["Phone", "Name"], [5551234567, "Ali"], ["(555) 222-3333", "B"]]))
        self.assertEqual(info.file_type, "xlsx")
        self.assertEqual(info.columns, ["Phone", "Name"])
        self.assertEqual(info.preview[0], ["5551234567", "Ali"])

    def test_rejects_bad_files(self):
        bad = [
            SimpleUploadedFile("a.txt", b"5551234567\n"),
            SimpleUploadedFile("a.csv", b""),
            SimpleUploadedFile("a.csv", b"PK\x03\x04 zip pretending to be csv"),
            SimpleUploadedFile("a.csv", b"5551234567\x00\x00binary"),
            SimpleUploadedFile("a.xlsx", b"not a zip at all"),
            SimpleUploadedFile("a.xlsx", b"PK\x03\x04broken zip"),
            csv_upload(["", "  ", ""]),
        ]
        for upload in bad:
            with self.subTest(name=upload.name, head=upload.read(12)):
                upload.seek(0)
                with self.assertRaises(InvalidFile):
                    inspect_upload(upload)

    def test_xlsx_without_workbook(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("hello.txt", "x")
        with self.assertRaises(InvalidFile):
            inspect_upload(SimpleUploadedFile("a.xlsx", buf.getvalue()))

    @override_settings(SCRUB_MAX_XLSX_UNPACKED_MB=0)
    def test_zip_bomb_guard(self):
        with self.assertRaises(InvalidFile):
            inspect_upload(xlsx_upload([["Phone"], [5551234567]]))

    @override_settings(SCRUB_MAX_FILE_MB=0)
    def test_size_limit(self):
        with self.assertRaises(InvalidFile):
            inspect_upload(csv_upload(["5551234567"]))
