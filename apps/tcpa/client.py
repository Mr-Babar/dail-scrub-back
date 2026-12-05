"""
TCPA Litigator List API client (plan 04, section 2.1; official docs tcpalitigatorlist.com/api-documentation).

    Single search           POST /scrub/phone/        phone_number, contact_name, type=all
    File, up to 3,000       POST /scrub/phones/       phones=[...], type=all, small_list=true  -> answer now
    File, more than 3,000   POST /scrub/phones/       phones=[...], type=all                   -> job_key
                            POST /scrub/phones/get/   key=<job_key>                            -> answer when ready

Login: Basic Auth from .env (never logged). Retries with growing waits; if the main server stays
down, ONE try on the backup server (TCPA: "for emergencies, not for constant use").

Paying twice is never risked for a big list: `submit` is sent again ONLY when TCPA surely never
got it (no connection, or HTTP 429/503 "not accepted"). After a timeout TCPA may already have
queued it, so it is not repeated (the numbers become "error"; the job can be started again).

Answer shapes (checked with real calls on 2026-12-05):
    single: {"results": {...one number...}, "match": {...}, "clean": {...}}
    mass:   {"results": [{...}, {...}], "match": {...}, "clean": {...} or [], "match_statistics": [...]}
    queued: {"status": "in_queue", "job_key": "..."}   (also while processing)
"""
import json
import logging
import time
from dataclasses import dataclass, field

import requests
from django.conf import settings
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from . import rules

log = logging.getLogger(__name__)
_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_NOT_ACCEPTED = {429, 503}  # TCPA refused the request before doing any work
_NOT_READY = {"in_queue", "processing", "queued"}


class TcpaApiError(Exception):
    retryable = True

    def __init__(self, message: str, *, http_status: int | None = None, attempts: int = 1, server: str = "main",
                 reached: bool = True):
        super().__init__(message)
        self.http_status = http_status
        self.attempts = attempts
        self.server = server
        self.reached = reached  # False = TCPA surely never got the request (safe to send again)


class TcpaCreditsError(TcpaApiError):
    """TCPA: {"error": "You do not have enough credits"}."""

    retryable = False


class TcpaAuthError(TcpaApiError):
    """TCPA: {"code": "rest_forbidden", ...} - wrong login or subscription not active."""

    retryable = False


@dataclass
class Record:
    """One number's answer: its status codes, and the person's name TCPA has for the number.
    Only status + reason are shown (decision 2026-12-05). The name is never shown: it only lets a
    later "name + number" search be answered from the database. TCPA's other fields (phone type,
    phone status, case title) are ignored."""

    codes: list[str] = field(default_factory=list)
    unclear: bool = False  # no codes, but TCPA says it is a bad number
    # e.g. ["John Vitorino"]: litigator numbers, single answers only (mass answers never carry a name)
    names: list[str] = field(default_factory=list)


@dataclass
class Answer:
    records: dict[int, Record]
    http_status: int = 200
    attempts: int = 1
    server: str = "main"


def _phone(value) -> int | None:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return int(digits) if len(digits) == 10 else None


def _names(item: dict) -> list[str]:
    """The person's name TCPA gives for a number, in the forms a user may type: TCPA's "name",
    "first middle last" and "first last" (distinct, non-empty)."""
    first, middle, last = (" ".join(str(item.get(k) or "").split()) for k in ("first_name", "middle_name", "last_name"))
    forms = (" ".join(str(item.get("name") or "").split()),
             " ".join(p for p in (first, middle, last) if p),
             " ".join(p for p in (first, last) if p))
    return list(dict.fromkeys(f for f in forms if f))


def parse(data) -> dict[int, Record]:
    """Every number TCPA answered for -> Record. Reads `results` (one object or a list), then
    numbers that only appear in `match` / `clean`."""
    records: dict[int, Record] = {}
    results = data.get("results") if isinstance(data, dict) else None
    items = results if isinstance(results, list) else [results] if isinstance(results, dict) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        phone = _phone(item.get("phone_number"))
        if phone is None:
            continue
        codes = rules.normalize_codes(item.get("status_array") or [])
        if not codes and item.get("status"):
            codes = rules.codes_from_text(item.get("status"))
        said_bad = str(item.get("clean", "")).strip() == "0" or item.get("is_bad_number") is True
        records[phone] = Record(codes=codes, unclear=not codes and said_bad, names=_names(item))
    if isinstance(data, dict):
        for phone_key, info in (data.get("match") or {}).items():
            phone = _phone(phone_key) if str(phone_key).isdigit() else None
            if phone is not None and phone not in records and isinstance(info, dict):
                codes = rules.codes_from_text(info.get("status") or info.get("type"))
                records[phone] = Record(codes=codes, unclear=not codes)
        for phone_key in data.get("clean") or {}:
            phone = _phone(phone_key) if str(phone_key).isdigit() else None
            if phone is not None and phone not in records:
                records[phone] = Record()
    return records


def redact(text: str) -> str:
    for secret in (settings.TCPA_PASSWORD, settings.TCPA_USERNAME):
        if secret:
            text = text.replace(secret, "***")
    return text


class TcpaClient:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    # ------------------------------------------------------------------ endpoints
    def single(self, phone: str, contact_name: str = "", sub_user: str = "") -> Answer:
        data = {"phone_number": phone, "type": settings.TCPA_TYPE}
        if contact_name:
            data["contact_name"] = contact_name  # in the BODY, never in the URL (privacy)
        if sub_user:
            data["sub_user"] = sub_user
        body, meta = self._post("/scrub/phone/", data, settings.TCPA_TIMEOUT_SECONDS)
        return Answer(parse(body), **meta)

    def small_list(self, phones: list[str], sub_user: str = "") -> Answer:
        data = {"phones": json.dumps(phones), "type": settings.TCPA_TYPE, "small_list": "true"}
        if sub_user:
            data["sub_user"] = sub_user
        body, meta = self._post("/scrub/phones/", data, self._timeout(len(phones)))
        return Answer(parse(body), **meta)

    def submit(self, phones: list[str], sub_user: str = "") -> tuple[str, dict]:
        """Big list: TCPA queues it and gives a job_key."""
        data = {"phones": json.dumps(phones), "type": settings.TCPA_TYPE}
        if sub_user:
            data["sub_user"] = sub_user
        body, meta = self._post("/scrub/phones/", data, self._timeout(len(phones)), repeat_safe=False)
        key = str(body.get("job_key") or "").strip() if isinstance(body, dict) else ""
        if not key:
            raise TcpaApiError("TCPA did not return a job_key.", http_status=meta["http_status"])
        return key, meta

    def result(self, job_key: str, numbers: int = 0) -> tuple[Answer | None, dict]:
        """None while TCPA is still working on the job."""
        body, meta = self._post("/scrub/phones/get/", {"key": job_key}, self._timeout(numbers))
        if isinstance(body, dict) and str(body.get("status", "")).lower() in _NOT_READY:
            return None, meta
        if isinstance(body, dict) and str(body.get("status", "")).lower() == "error":
            raise TcpaApiError("TCPA says the job failed.", http_status=meta["http_status"])
        return Answer(parse(body), **meta), meta

    # ------------------------------------------------------------------ transport
    @staticmethod
    def _timeout(numbers: int) -> int:
        return max(settings.TCPA_TIMEOUT_SECONDS, (numbers // 1000 + 1) * settings.TCPA_SECONDS_PER_1000)

    def _post(self, path: str, data: dict, timeout: int, *, repeat_safe: bool = True):
        """`repeat_safe=False`: send again only if TCPA surely never got the request."""
        if not (settings.TCPA_USERNAME and settings.TCPA_PASSWORD):
            raise TcpaAuthError("TCPA_USERNAME / TCPA_PASSWORD are not set.")
        servers = [("main", settings.TCPA_URL)]
        if settings.TCPA_BACKUP_URL:
            servers.append(("backup", settings.TCPA_BACKUP_URL))
        last: TcpaApiError | None = None
        attempts = 0
        for server, base in servers:
            tries = settings.TCPA_MAX_RETRIES + 1 if server == "main" else 1
            for attempt in range(1, tries + 1):
                attempts += 1
                try:
                    return self._once(base.rstrip("/") + path, data, timeout, server, attempts)
                except TcpaApiError as exc:
                    if not exc.retryable or (exc.reached and not repeat_safe):
                        raise
                    last = exc
                    if attempt < tries:
                        log.warning("tcpa retry server=%s attempt=%s error=%s", server, attempt, str(exc)[:200])
                        time.sleep(min(2 ** (attempt - 1), 30))
            if server == "main" and len(servers) > 1:
                log.error("tcpa main server failed %s times, trying the backup server once", tries)
        raise last or TcpaApiError("No answer from TCPA.")

    def _once(self, url: str, data: dict, timeout: int, server: str, attempts: int):
        auth = (settings.TCPA_USERNAME, settings.TCPA_PASSWORD)
        try:
            resp = self.session.post(url, data=data, auth=auth, timeout=timeout)
        except requests.RequestException as exc:
            raise TcpaApiError(redact(f"{type(exc).__name__}: {exc}"), attempts=attempts, server=server,
                               reached=not _never_sent(exc)) from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if "enough credits" in str(body.get("error", "")).lower():
                raise TcpaCreditsError("TCPA credits ran out.", http_status=resp.status_code,
                                       attempts=attempts, server=server)
            if body.get("code") == "rest_forbidden" or resp.status_code in (401, 403):
                raise TcpaAuthError("TCPA login not accepted (or subscription not active).",
                                    http_status=resp.status_code, attempts=attempts, server=server)
        if resp.status_code in _RETRY_STATUS:
            raise TcpaApiError(f"HTTP {resp.status_code}", http_status=resp.status_code,
                               attempts=attempts, server=server, reached=resp.status_code not in _NOT_ACCEPTED)
        problem = None
        if resp.status_code >= 400 or body is None:
            problem = f"HTTP {resp.status_code}: {resp.text[:200]}"
        elif isinstance(body, dict) and body.get("error") and "results" not in body:
            problem = f"TCPA error: {str(body['error'])[:200]}"  # e.g. an unknown job key
        if problem:
            error = TcpaApiError(redact(problem), http_status=resp.status_code, attempts=attempts, server=server)
            error.retryable = False
            raise error
        return body, {"http_status": resp.status_code, "attempts": attempts, "server": server}


def _never_sent(exc: requests.RequestException) -> bool:
    """True when the connection was never made (refused, DNS, connect timeout) - TCPA got nothing."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(exc, requests.ConnectionError) and isinstance(reason, (NewConnectionError, ConnectTimeoutError))
