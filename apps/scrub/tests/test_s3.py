"""S3 storage, tested against a fake S3 (moto): no real AWS account, no cost."""
import json
import os
from io import StringIO
from unittest import mock

import boto3
from django.core.management import CommandError, call_command
from django.test import override_settings
from moto import mock_aws

from apps.scrub import storage as storage_module
from apps.scrub.models import ScrubFile

from .helpers import ScrubTestCase, csv_upload

BUCKET = "dail-scrub-test"
S3_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    "private": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": BUCKET, "region_name": "us-east-1", "location": "private",
            "default_acl": None, "file_overwrite": False,
            "object_parameters": {"ServerSideEncryption": "AES256"},
            "querystring_auth": True, "querystring_expire": 60,
        },
    },
}
FAKE_KEYS = {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "us-east-1"}


@override_settings(STORAGE_BACKEND="s3", STORAGES=S3_STORAGES, AWS_STORAGE_BUCKET_NAME=BUCKET,
                   AWS_S3_REGION_NAME="us-east-1", AWS_S3_LOCATION="private", AWS_S3_ENDPOINT_URL=None,
                   AWS_S3_KMS_KEY_ID="")
class S3StorageTests(ScrubTestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, FAKE_KEYS)
        env.start()
        self.addCleanup(env.stop)
        self.aws = mock_aws()
        self.aws.start()
        self.addCleanup(self.aws.stop)
        self.s3 = boto3.client("s3", region_name="us-east-1")
        self.s3.create_bucket(Bucket=BUCKET)
        storage_module.reset_private_storage()
        self.addCleanup(storage_module.reset_private_storage)
        super().setUp()

    def keys(self, prefix="private/"):
        return [o["Key"] for o in self.s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])]

    def test_upload_job_and_export_through_s3(self):
        self.bla.bad["5552220002"] = "litigator"
        job = self.run_file_job(["phone", "(555) 222-0001", "5552220002", "x"], user=self.emp)
        self.assertEqual((job["status"], job["valid_count"], job["flagged_count"]), ("completed", 2, 1))

        stored = ScrubFile.objects.get(pk__in=[ScrubFile.objects.latest("created_at").pk])
        key = f"private/{stored.file.name}"
        self.assertIn(key, self.keys())
        head = self.s3.head_object(Bucket=BUCKET, Key=key)
        self.assertEqual(head["ServerSideEncryption"], "AES256")  # encrypted at rest
        self.assertFalse(os.listdir(self.storage))  # nothing written to the local disk

        # Data Bank export: built in a temp file, stored in S3, streamed back through the app
        self.as_user(self.emp)
        with self.captureOnCommitCallbacks(execute=True):
            export = self.client.post("/api/v1/bla/bank/exports/", {}, format="json").data
        export = self.client.get(f"/api/v1/bla/bank/exports/{export['id']}/").data
        self.assertEqual(export["state"], "completed")
        self.assertTrue(any(k.startswith("private/bla_exports/") for k in self.keys()))
        link = self.client.post(f"/api/v1/bla/bank/exports/{export['id']}/download-link/").data
        _, rows = self.fetch(link["url"])
        self.assertEqual([r[0] for r in rows[1:]], ["5552220001", "5552220002"])

    def test_no_public_url_and_old_files_deleted(self):
        self.as_user(self.emp)
        up = self.upload(csv_upload(["5552220001"]))
        self.assertNotIn("url", up.data)
        from apps.scrub import tasks

        ScrubFile.objects.filter(pk=up.data["id"]).update(created_at="2000-01-01T00:00:00Z")
        self.assertEqual(tasks.delete_old_files(), 1)
        self.assertEqual([k for k in self.keys() if "/scrub/" in k], [])

    def test_https_only_policy(self):
        """The fake S3 treats every request as plain HTTP, so the policy is checked as text here
        (with it active, the fake S3 would refuse even the test's own calls)."""
        from apps.scrub.management.commands.setup_s3_bucket import Command

        cmd = Command()
        cmd.s3, cmd.bucket = self.s3, BUCKET
        self.assertFalse(cmd._tls_ok())
        cmd._set_tls()
        statement = json.loads(self.s3.get_bucket_policy(Bucket=BUCKET)["Policy"])["Statement"][0]
        self.assertEqual((statement["Effect"], statement["Action"]), ("Deny", "s3:*"))
        self.assertEqual(statement["Condition"], {"Bool": {"aws:SecureTransport": "false"}})
        self.assertTrue(cmd._tls_ok())

    @mock.patch("apps.scrub.management.commands.setup_s3_bucket.Command._set_tls")
    @mock.patch("apps.scrub.management.commands.setup_s3_bucket.Command._tls_ok", return_value=True)
    def test_setup_command_secures_bucket(self, _tls_ok, _set_tls):
        out = StringIO()
        with self.assertRaises(CommandError):  # check only: things are missing
            call_command("setup_s3_bucket", stdout=out)
        self.assertIn("missing", out.getvalue())

        out = StringIO()
        call_command("setup_s3_bucket", "--apply", stdout=out)
        self.assertIn("ready", out.getvalue())
        pab = self.s3.get_public_access_block(Bucket=BUCKET)["PublicAccessBlockConfiguration"]
        self.assertTrue(all(pab.values()))
        enc = self.s3.get_bucket_encryption(Bucket=BUCKET)["ServerSideEncryptionConfiguration"]["Rules"][0]
        self.assertEqual(enc["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"], "AES256")
        rules = {r["ID"]: r for r in self.s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)["Rules"]}
        self.assertEqual(rules["dail-scrub-scrub"]["Filter"]["Prefix"], "private/scrub/")
        self.assertEqual(rules["dail-scrub-scrub"]["Expiration"]["Days"], 8)
        self.assertEqual(self.keys("private/scrub/healthcheck/"), [])  # round-trip object removed

        out = StringIO()
        call_command("setup_s3_bucket", stdout=out)  # now a clean check passes
        self.assertNotIn("FAIL", out.getvalue())

    @mock.patch("apps.scrub.management.commands.setup_s3_bucket.Command._set_tls")
    @mock.patch("apps.scrub.management.commands.setup_s3_bucket.Command._tls_ok", return_value=True)
    def test_create_missing_bucket(self, _tls_ok, _set_tls):
        new = {**S3_STORAGES, "private": {**S3_STORAGES["private"],
                                          "OPTIONS": {**S3_STORAGES["private"]["OPTIONS"], "bucket_name": "dail-scrub-new"}}}
        with override_settings(AWS_STORAGE_BUCKET_NAME="dail-scrub-new", STORAGES=new):
            storage_module.reset_private_storage()
            with self.assertRaises(CommandError):
                call_command("setup_s3_bucket", stdout=StringIO())
            call_command("setup_s3_bucket", "--apply", "--create", stdout=StringIO())
        self.s3.head_bucket(Bucket="dail-scrub-new")


class LocalStorageFolderTests(ScrubTestCase):
    """The local folder follows the setting at USE time (bug fix: it was fixed at start-up)."""

    def test_files_go_to_the_configured_folder(self):
        self.as_user(self.emp)
        up = self.upload(csv_upload(["5552220001"]))
        stored = ScrubFile.objects.get(pk=up.data["id"])
        self.assertTrue(stored.file.path.startswith(os.path.abspath(self.storage)))
