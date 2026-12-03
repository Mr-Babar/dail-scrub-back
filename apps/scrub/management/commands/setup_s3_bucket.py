"""
Create / secure / check the private S3 bucket for uploads and exports.

    python manage.py setup_s3_bucket                 # CHECK only: shows what is OK / missing
    python manage.py setup_s3_bucket --apply         # fix everything that is missing
    python manage.py setup_s3_bucket --apply --create  # also create the bucket if it does not exist

Uses AWS_STORAGE_BUCKET_NAME / AWS_S3_REGION_NAME / AWS_S3_LOCATION / AWS_S3_KMS_KEY_ID from .env.
Keys come from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (env) or the server's IAM role.

What "secure" means here:
  1. Block ALL public access (4 switches)
  2. Bucket owner enforced (no per-file ACLs -> nothing can be made public by mistake)
  3. Encryption at rest by default (SSE-S3 AES256, or KMS when AWS_S3_KMS_KEY_ID is set)
  4. HTTPS only (bucket policy denies plain HTTP)
  5. Lifecycle: uploads + exports deleted after the keep period (+1 day safety),
     unfinished multipart uploads removed after 1 day, old versions removed after 1 day
  6. Round trip: write -> read -> check encryption -> delete one test object through the app
"""
import json
import uuid

import boto3
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

TLS_SID = "DenyInsecureTransport"
RULE_PREFIX = "dail-scrub-"
FOLDERS = ("scrub/", "bla_exports/")


class Command(BaseCommand):
    help = "Create, secure and check the private S3 bucket (uploads + exports)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Fix every setting that is missing.")
        parser.add_argument("--create", action="store_true", help="Create the bucket if it does not exist.")

    # ------------------------------------------------------------------ main
    def handle(self, *args, apply=False, create=False, **options):
        bucket = settings.AWS_STORAGE_BUCKET_NAME
        if not bucket:
            raise CommandError("Set AWS_STORAGE_BUCKET_NAME in .env first.")
        self.s3 = boto3.client(
            "s3", region_name=settings.AWS_S3_REGION_NAME, endpoint_url=settings.AWS_S3_ENDPOINT_URL
        )
        self.bucket = bucket
        self.apply = apply
        self.results = []

        if not self._bucket_exists():
            if not create:
                raise CommandError(f'Bucket "{bucket}" not found. Run again with --apply --create.')
            self._create_bucket()

        self._check("Block all public access", self._public_access_ok, self._set_public_access)
        self._check("Bucket owner enforced (no ACLs)", self._ownership_ok, self._set_ownership)
        self._check("Encryption at rest", self._encryption_ok, self._set_encryption)
        self._check("HTTPS only", self._tls_ok, self._set_tls)
        self._check(f"Delete files after {self._keep_days()} days", self._lifecycle_ok, self._set_lifecycle)
        if settings.STORAGE_BACKEND == "s3":
            self._round_trip()
        else:
            self.results.append(("Round trip through the app", None, "skipped: STORAGE_BACKEND is not s3"))

        self._report()

    # ------------------------------------------------------------------ helpers
    def _keep_days(self) -> int:
        return settings.SCRUB_FILE_KEEP_DAYS + 1

    def _prefix(self, folder: str) -> str:
        location = settings.AWS_S3_LOCATION.strip("/")
        return f"{location}/{folder}" if location else folder

    def _check(self, name, is_ok, fix):
        if is_ok():
            self.results.append((name, True, "OK"))
        elif self.apply:
            fix()
            self.results.append((name, is_ok(), "fixed"))
        else:
            self.results.append((name, False, "missing (run with --apply)"))

    def _report(self):
        width = max(len(r[0]) for r in self.results)
        self.stdout.write(f'\nBucket: {self.bucket} ({settings.AWS_S3_REGION_NAME})\n')
        failed = False
        for name, ok, note in self.results:
            mark = "SKIP" if ok is None else ("OK  " if ok else "FAIL")
            failed |= ok is False
            line = f"  [{mark}] {name.ljust(width)}  {note}"
            self.stdout.write(self.style.SUCCESS(line) if ok else self.style.WARNING(line))
        if failed:
            raise CommandError("Some checks failed.")
        self.stdout.write(self.style.SUCCESS("\nThe bucket is private, encrypted and ready.\n"))

    # ------------------------------------------------------------------ bucket
    def _bucket_exists(self) -> bool:
        try:
            self.s3.head_bucket(Bucket=self.bucket)
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchBucket", "NotFound"):
                return False
            raise CommandError(f"Cannot open the bucket: {exc}") from None

    def _create_bucket(self):
        params = {"Bucket": self.bucket}
        if settings.AWS_S3_REGION_NAME != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": settings.AWS_S3_REGION_NAME}
        self.s3.create_bucket(**params)
        self.results.append(("Bucket created", True, self.bucket))

    # 1. public access
    def _public_access_ok(self) -> bool:
        try:
            conf = self.s3.get_public_access_block(Bucket=self.bucket)["PublicAccessBlockConfiguration"]
        except ClientError:
            return False
        return all(conf.get(k) for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy",
                                          "RestrictPublicBuckets"))

    def _set_public_access(self):
        self.s3.put_public_access_block(Bucket=self.bucket, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
        })

    # 2. ownership
    def _ownership_ok(self) -> bool:
        try:
            rules = self.s3.get_bucket_ownership_controls(Bucket=self.bucket)["OwnershipControls"]["Rules"]
        except ClientError:
            return False
        return any(r.get("ObjectOwnership") == "BucketOwnerEnforced" for r in rules)

    def _set_ownership(self):
        self.s3.put_bucket_ownership_controls(
            Bucket=self.bucket, OwnershipControls={"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
        )

    # 3. encryption
    def _wanted_sse(self) -> dict:
        if settings.AWS_S3_KMS_KEY_ID:
            return {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": settings.AWS_S3_KMS_KEY_ID}
        return {"SSEAlgorithm": "AES256"}

    def _encryption_ok(self) -> bool:
        try:
            rules = self.s3.get_bucket_encryption(Bucket=self.bucket)["ServerSideEncryptionConfiguration"]["Rules"]
        except ClientError:
            return False
        wanted = self._wanted_sse()["SSEAlgorithm"]
        return any(r["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == wanted for r in rules)

    def _set_encryption(self):
        self.s3.put_bucket_encryption(Bucket=self.bucket, ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": self._wanted_sse(), "BucketKeyEnabled": True}]
        })

    # 4. HTTPS only
    def _policy(self) -> dict:
        try:
            return json.loads(self.s3.get_bucket_policy(Bucket=self.bucket)["Policy"])
        except ClientError:
            return {"Version": "2012-10-17", "Statement": []}

    def _tls_ok(self) -> bool:
        return any(s.get("Sid") == TLS_SID for s in self._policy().get("Statement", []))

    def _set_tls(self):
        policy = self._policy()
        policy["Statement"] = [s for s in policy.get("Statement", []) if s.get("Sid") != TLS_SID]
        policy["Statement"].append({
            "Sid": TLS_SID, "Effect": "Deny", "Principal": "*", "Action": "s3:*",
            "Resource": [f"arn:aws:s3:::{self.bucket}", f"arn:aws:s3:::{self.bucket}/*"],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        })
        self.s3.put_bucket_policy(Bucket=self.bucket, Policy=json.dumps(policy))

    # 5. lifecycle
    def _our_rules(self) -> list[dict]:
        rules = [
            {
                "ID": f"{RULE_PREFIX}{folder.strip('/')}",
                "Filter": {"Prefix": self._prefix(folder)},
                "Status": "Enabled",
                "Expiration": {"Days": self._keep_days()},
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
            }
            for folder in FOLDERS
        ]
        rules.append({
            "ID": f"{RULE_PREFIX}abort-unfinished-uploads",
            "Filter": {"Prefix": ""},
            "Status": "Enabled",
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
        })
        return rules

    def _current_rules(self) -> list[dict]:
        try:
            return self.s3.get_bucket_lifecycle_configuration(Bucket=self.bucket)["Rules"]
        except ClientError:
            return []

    def _lifecycle_ok(self) -> bool:
        current = {r["ID"]: r for r in self._current_rules()}
        for rule in self._our_rules():
            have = current.get(rule["ID"])
            if not have or have.get("Status") != "Enabled":
                return False
            if "Expiration" in rule and have.get("Expiration", {}).get("Days") != rule["Expiration"]["Days"]:
                return False
        return True

    def _set_lifecycle(self):
        others = [r for r in self._current_rules() if not r["ID"].startswith(RULE_PREFIX)]
        self.s3.put_bucket_lifecycle_configuration(
            Bucket=self.bucket, LifecycleConfiguration={"Rules": others + self._our_rules()}
        )

    # 6. round trip through the app's own storage
    def _round_trip(self):
        from django.core.files.base import ContentFile

        from apps.scrub.storage import private_storage

        storage = private_storage()
        name = None
        try:
            name = storage.save(f"scrub/healthcheck/{uuid.uuid4().hex}.txt", ContentFile(b"ok"))
            with storage.open(name, "rb") as fh:
                ok = fh.read() == b"ok"
            head = self.s3.head_object(Bucket=self.bucket, Key=self._prefix("") + name)
            encrypted = head.get("ServerSideEncryption") in ("AES256", "aws:kms")
            self.results.append(("Round trip through the app", ok and encrypted,
                                 "write / read / encrypted / delete" if ok and encrypted else "failed"))
        except Exception as exc:  # wrong keys, no permission, ...
            self.results.append(("Round trip through the app", False, f"{type(exc).__name__}: {exc}"[:120]))
        finally:
            if name:
                storage.delete(name)
