"""
Send a SIGNED webhook request exactly like TCPA does (plan 04, section 4.3), to test the webhook
locally or through a tunnel. Uses TCPA_WEBHOOK_SECRET from .env; the secret is never printed.

    python manage.py tcpa_webhook_test                          # TCPA's "test" button
    python manage.py tcpa_webhook_test --job-key <key>          # "result ready" for a waiting job
    python manage.py tcpa_webhook_test --job-key <key> --status error
    python manage.py tcpa_webhook_test --url https://<tunnel>/api/v1/tcpa/webhook/
    python manage.py tcpa_webhook_test --bad-signature          # must answer 401
"""
import hashlib
import hmac
import json

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Send a signed TCPA webhook request (like TCPA) to test the webhook."

    def add_arguments(self, parser):
        parser.add_argument("--url", default="http://localhost:8001/api/v1/tcpa/webhook/")
        parser.add_argument("--job-key", default="test")
        parser.add_argument("--status", default=None, help="test | result_ready | error")
        parser.add_argument("--bad-signature", action="store_true", help="sign with a wrong secret")

    def handle(self, *args, url, job_key, status, bad_signature, **options):
        secret = settings.TCPA_WEBHOOK_SECRET
        if not secret:
            raise CommandError("TCPA_WEBHOOK_SECRET is empty in .env (the webhook answers 404 without it).")
        status = status or ("test" if job_key == "test" else "result_ready")
        raw = json.dumps({"job_key": job_key, "status": status}).encode()
        key = b"wrong-secret" if bad_signature else secret.encode()
        signature = "sha256=" + hmac.new(key, raw, hashlib.sha256).hexdigest()
        try:
            resp = requests.post(url, data=raw, timeout=10,
                                 headers={"Content-Type": "application/json", "X-Webhook-Signature": signature})
        except requests.RequestException as exc:
            raise CommandError(f"Could not reach {url}: {type(exc).__name__}") from None
        self.stdout.write(f'POST {url}  {{"job_key": "{job_key}", "status": "{status}"}}')
        self.stdout.write(f"-> HTTP {resp.status_code} {resp.text[:300]}")
        expected = 401 if bad_signature else 200
        if resp.status_code != expected:
            raise CommandError(f"Expected HTTP {expected}.")
        self.stdout.write(self.style.SUCCESS("OK"))
