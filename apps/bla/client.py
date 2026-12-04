"""
Blacklist Alliance API client (plan 03, section 2.1).

Same API and request as the old project (bulk lookup, v3):
    POST {BLA_BULK_URL}{API_KEY}   body {"phones": ["5551234567", ...]}

Differences (old project bugs fixed):
  * the key comes from .env and is REMOVED from every log line and error text,
  * fixed batch size (BLA_BATCH_SIZE), timeouts, retries with growing waits,
  * reads both "suppression" and "supression" (the API's spelling, see blacklist_response.txt),
  * single search uses the SAME bulk endpoint with one number -> one parser, one rule.
"""
import json
import logging
import re
import time
from dataclasses import dataclass, field

import requests
from django.conf import settings

log = logging.getLogger(__name__)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class BlaApiError(Exception):
    def __init__(self, message: str, *, http_status: int | None = None, attempts: int = 1):
        super().__init__(message)
        self.http_status = http_status
        self.attempts = attempts


@dataclass
class BulkAnswer:
    suppressed: set[str] = field(default_factory=set)
    reasons: dict = field(default_factory=dict)
    carriers: dict = field(default_factory=dict)
    wireless: set[str] = field(default_factory=set)
    http_status: int = 200
    attempts: int = 1


def redact(text: str) -> str:
    key = settings.BLA_API_KEY
    return text.replace(key, "***") if key else text


class BlaClient:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({"accept": "application/json", "content-type": "application/json"})

    def bulk_lookup(self, phones: list[str], timeout: int | None = None) -> BulkAnswer:
        if not settings.BLA_API_KEY:
            raise BlaApiError("BLA_API_KEY is not set.")
        url = f"{settings.BLA_BULK_URL}{settings.BLA_API_KEY}"
        retries = settings.BLA_MAX_RETRIES
        last_status = None
        for attempt in range(1, retries + 2):
            try:
                resp = self.session.post(url, json={"phones": phones},
                                         timeout=timeout or settings.BLA_TIMEOUT_SECONDS)
            except requests.RequestException as exc:
                error = redact(f"{type(exc).__name__}: {exc}")
                if attempt > retries:
                    raise BlaApiError(error, attempts=attempt) from None
                log.warning("bla api retry attempt=%s numbers=%s error=%s", attempt, len(phones), error[:200])
                time.sleep(self._wait(attempt))
                continue
            last_status = resp.status_code
            if resp.status_code in _RETRY_STATUS and attempt <= retries:
                log.warning("bla api retry attempt=%s status=%s", attempt, resp.status_code)
                time.sleep(self._wait(attempt, resp.headers.get("Retry-After")))
                continue
            if resp.status_code >= 400:
                raise BlaApiError(
                    redact(f"HTTP {resp.status_code}: {resp.text[:200]}"),
                    http_status=resp.status_code, attempts=attempt,
                )
            answer = self._parse(resp.text, resp.status_code)
            answer.attempts = attempt
            return answer
        raise BlaApiError("No answer from the BLA API.", http_status=last_status, attempts=retries + 1)

    @staticmethod
    def _wait(attempt: int, retry_after: str | None = None) -> float:
        if retry_after and retry_after.isdigit():
            return min(int(retry_after), 30)
        return min(2 ** (attempt - 1), 30)

    @staticmethod
    def _parse(text: str, http_status: int) -> BulkAnswer:
        try:
            data = json.loads(text)
        except ValueError:
            try:  # the API sometimes sends raw control characters inside strings
                data = json.loads(_CONTROL_CHARS.sub("", text))
            except ValueError:
                raise BlaApiError("The BLA API sent an answer that is not JSON.", http_status=http_status) from None
        if not isinstance(data, dict) or data.get("status") != "success":
            status = data.get("status") if isinstance(data, dict) else None
            raise BlaApiError(redact(f"BLA API status: {status!r}"), http_status=http_status)
        # Both spellings: "supression" is what the API sends; read both, never miss one.
        suppressed = list(data.get("suppression") or []) + list(data.get("supression") or [])
        return BulkAnswer(
            suppressed={str(p) for p in suppressed},
            reasons={str(k): v for k, v in (data.get("reasons") or {}).items()},
            carriers={str(k): v for k, v in (data.get("carrier") or {}).items() if isinstance(v, dict)},
            wireless={str(p) for p in (data.get("wireless") or [])},
            http_status=http_status,
        )
