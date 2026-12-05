"""TCPA Litigator app (plan 04): status-code rule, the REAL answers, API client, single search
(number / name + number), files (small lists + TCPA queued jobs), webhook, usage, maintenance."""
import datetime as dt
import hashlib
import hmac
import json
import re
from unittest import mock

import requests
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.accounts.tests.factories import give_role, make_role
from apps.common.partitions import day_partitions
from apps.scrub import pipeline
from apps.scrub.models import CheckStatus, JobStatus, ScrubJob
from apps.scrub.tests.helpers import BH, ScrubTestCase, csv_upload
from apps.tcpa import rules
from apps.tcpa.client import TcpaApiError, TcpaAuthError, TcpaClient, TcpaCreditsError, parse
from apps.tcpa.models import (
    CallKind, NameSource, RemoteState, TcpaApiCall, TcpaCode, TcpaNameSearch, TcpaRemoteJob, name_key,
)
from apps.tcpa.tasks import cleanup, maintain_partitions

C, F = CheckStatus.CLEAN, CheckStatus.FLAGGED

# ---------------------------------------------------------------- real TCPA answers (2026-12-05)
REAL_MASS = {  # POST /scrub/phones/ small_list=true (a queued job's result has the same shape)
    "meta": {"scrub_price": 0},
    "match_statistics": [],
    "match": {
        "2012325008": {"phone_number": "2012325008", "status": "FEDERAL_DNC | STATE_DNC | STATE_DNC"},
        "6319796917": {"phone_number": "6319796917", "status": "FEDERAL_DNC | DNC_COMPLAINERS | TCPA | STATE_DNC"},
    },
    "clean": {"9878987898": {"phone_number": "9878987898"}},
    "results": [
        {"phone_number": "9878987898", "clean": 1, "is_bad_number": False},
        {"phone_number": "2012325008", "status": "FEDERAL_DNC | STATE_DNC | STATE_DNC",
         "status_array": ["federal_dnc", "state_dnc", "state_dnc"], "is_bad_number": True, "clean": 0},
        {"phone_number": "6319796917", "status": "FEDERAL_DNC | DNC_COMPLAINERS | TCPA | STATE_DNC",
         "status_array": ["federal_dnc", "dnc_complainers", "tcpa", "state_dnc"], "is_bad_number": True, "clean": 0},
    ],
}
REAL_SINGLE_WITH_NAME = {  # POST /scrub/phone/ with contact_name="John Smith"
    "match": {"2012325008": {"type": "State DNC | Federal DNC"}, "phone_number": "2012325008"},
    "results": {"phone_number": "2012325008", "status_array": ["state_dnc", "federal_dnc"], "clean": 0,
                "is_bad_number": True, "status": "State DNC | Federal DNC"},
}
REAL_SINGLE_GOOD = {
    "clean": {"9878987898": {"phone_number": "9878987898"}},
    "results": {"phone_number": "9878987898", "clean": 1, "is_bad_number": False},
}
REAL_QUEUED = {"status": "in_queue", "job_key": "08f7397cc476ced0bd5eed5e2a80c667"}
# A litigator number. Both answers carry extra fields (phone type, case ...) that are NOT used:
# only status + reason are kept (decision 2026-12-05).
REAL_SINGLE_LITIGATOR = {
    "meta": {"scrub_price": 0, "coins_price": 0},
    "match": {"6319796917": {"type": "TCPA | State DNC | Federal DNC | DNC Complainers"},
              "phone_number": "6319796917"},
    "results": {"first_name": None, "middle_name": None, "last_name": None, "case_title": "",
                "multiple_cases": "0", "phone_type": "Landline",
                "status_array": ["tcpa", "state_dnc", "federal_dnc", "dnc_complainers"], "phone_status": "",
                "clean": 0, "is_bad_number": True, "phone_number": "6319796917",
                "created_at": "2021-01-31 20:52:21", "updated_at": "2021-01-31 20:52:21",
                "status": "TCPA | State DNC | Federal DNC | DNC Complainers", "name": None},
}
REAL_SINGLE_NAMED_LITIGATOR = {  # number only: TCPA gives the litigator's name (also its docs example)
    "meta": {"scrub_price": 0, "coins_price": 0},
    "match": {"7276089538": {"type": "TCPA | State DNC | Federal DNC"}, "phone_number": "7276089538"},
    "results": {"first_name": "John", "middle_name": "", "last_name": "Vitorino", "case_title": "",
                "multiple_cases": "1", "phone_type": "Mobile", "status_array": ["tcpa", "state_dnc", "federal_dnc"],
                "phone_status": "Listed in Complaint", "clean": 0, "is_bad_number": True,
                "phone_number": "7276089538", "created_at": "2018-07-27 10:31:16",
                "updated_at": "2018-07-27 10:31:16", "status": "TCPA | State DNC | Federal DNC",
                "name": "John Vitorino"},
}
REAL_MASS_LITIGATOR = {
    "meta": {"scrub_price": 0, "coins_price": 0}, "match_statistics": [],
    "match": {"6319796917": {"phone_number": "6319796917", "status": "FEDERAL_DNC | DNC_COMPLAINERS | TCPA | STATE_DNC"}},
    "clean": [],  # an EMPTY "clean" comes as a list, not an object
    "results": [{"phone_number": "6319796917", "status": "FEDERAL_DNC | DNC_COMPLAINERS | TCPA | STATE_DNC",
                 "first_name": "", "middle_name": "", "last_name": "", "case_title": "", "multiple_cases": "",
                 "phone_type": "", "phone_status": "", "created_at": "", "updated_at": "",
                 "status_array": ["federal_dnc", "dnc_complainers", "tcpa", "state_dnc"],
                 "is_bad_number": True, "clean": 0}],
}


@override_settings(TCPA_CLEAN_CODES=["federal_dnc"])
class RuleTests(SimpleTestCase):
    def test_status_codes_decide(self):
        cases = [
            ([], (C, "")),
            (["federal_dnc"], (C, "Federal DNC")),
            (["federal_dnc", "state_dnc"], (F, "Federal DNC | State DNC")),
            (["state_dnc"], (F, "State DNC")),
            (["tcpa"], (F, "TCPA")),
            (["troll"], (F, "TCPA Troll")),
            (["nra"], (F, "NRA")),
            (["dnc_complainers"], (F, "DNC Complainers")),
            (["tcpa", "federal_dnc"], (F, "TCPA | Federal DNC")),
            (["brand_new_list"], (F, "Brand New List")),  # a code TCPA adds one day -> bad
        ]
        for codes, expected in cases:
            with self.subTest(codes=codes):
                self.assertEqual(rules.classify(codes), expected)

    def test_unclear_answer_is_bad(self):
        self.assertEqual(rules.classify([], unclear=True), (F, "Unclear answer"))

    def test_codes_in_every_style_tcpa_writes(self):
        self.assertEqual(rules.normalize_codes(["state_dnc", "FEDERAL_DNC", "state_dnc", " "]),
                         ["federal_dnc", "state_dnc"])
        self.assertEqual(rules.codes_from_text("FEDERAL_DNC | STATE_DNC | STATE_DNC"), ["federal_dnc", "state_dnc"])
        self.assertEqual(rules.codes_from_text("State DNC | Federal DNC"), ["federal_dnc", "state_dnc"])
        self.assertEqual(rules.codes_from_text("TCPA Troll"), ["troll"])
        self.assertEqual(rules.codes_from_text(""), [])

    @override_settings(TCPA_CLEAN_CODES=[])
    def test_clean_codes_come_from_settings(self):
        self.assertEqual(rules.classify(["federal_dnc"])[0], F)


@override_settings(TCPA_CLEAN_CODES=["federal_dnc"])
class ParseTests(SimpleTestCase):
    def test_real_mass_answer(self):
        records = parse(REAL_MASS)
        self.assertEqual(set(records), {9878987898, 2012325008, 6319796917})
        self.assertEqual((records[9878987898].codes, records[9878987898].unclear), ([], False))
        self.assertEqual(records[2012325008].codes, ["federal_dnc", "state_dnc"])  # duplicate removed
        self.assertEqual(records[6319796917].codes, ["tcpa", "dnc_complainers", "federal_dnc", "state_dnc"])
        decided = {p: rules.classify(r.codes, r.unclear) for p, r in records.items()}
        self.assertEqual(decided[9878987898], (C, ""))
        self.assertEqual(decided[2012325008], (F, "Federal DNC | State DNC"))
        self.assertEqual(decided[6319796917], (F, "TCPA | DNC Complainers | Federal DNC | State DNC"))

    def test_real_single_answers(self):
        records = parse(REAL_SINGLE_WITH_NAME)
        self.assertEqual(list(records), [2012325008])  # "phone_number" inside "match" is not a number
        self.assertEqual(records[2012325008].codes, ["federal_dnc", "state_dnc"])
        good = parse(REAL_SINGLE_GOOD)[9878987898]
        self.assertEqual((good.codes, good.unclear), ([], False))

    def test_real_litigator_answers(self):
        """Single and mass give the same status codes; nothing else is kept from the answer
        (TCPA has no name for this litigator number)."""
        single = parse(REAL_SINGLE_LITIGATOR)[6319796917]
        mass = parse(REAL_MASS_LITIGATOR)[6319796917]
        codes = ["tcpa", "dnc_complainers", "federal_dnc", "state_dnc"]
        self.assertEqual(vars(single), {"codes": codes, "unclear": False, "names": []})
        self.assertEqual(vars(mass), vars(single))
        self.assertEqual(rules.classify(single.codes), (F, "TCPA | DNC Complainers | Federal DNC | State DNC"))

    def test_the_name_tcpa_gives_for_a_number(self):
        named = parse(REAL_SINGLE_NAMED_LITIGATOR)[7276089538]
        self.assertEqual(vars(named), {"codes": ["tcpa", "federal_dnc", "state_dnc"], "unclear": False,
                                       "names": ["John Vitorino"]})
        full = parse({"results": {"phone_number": "2012325008", "status_array": ["tcpa"], "name": "John Q. Public",
                                  "first_name": " John ", "middle_name": "Q", "last_name": "Public"}})[2012325008]
        self.assertEqual(full.names, ["John Q. Public", "John Q Public", "John Public"])  # forms a user may type
        self.assertEqual(parse(REAL_SINGLE_GOOD)[9878987898].names, [])

    def test_unclear_and_partial_answers(self):
        self.assertTrue(parse({"results": [{"phone_number": "2015550123", "clean": 0, "is_bad_number": True}]})
                        [2015550123].unclear)
        # status only as text, phone with +1 and punctuation
        record = parse({"results": [{"phone_number": "+1 (209) 390-2610", "status": "TCPA Troll"}]})[2093902610]
        self.assertEqual((record.codes, record.unclear), (["troll"], False))
        only_lists = parse({"match": {"2012325008": {"status": "STATE_DNC"}}, "clean": {"9878987898": {}}})
        self.assertEqual((only_lists[2012325008].codes, only_lists[9878987898].codes), (["state_dnc"], []))
        self.assertEqual(parse(REAL_QUEUED), {})
        self.assertEqual(parse(None), {})


def _resp(status=200, body=None, text=None):
    r = mock.Mock(spec=requests.Response)
    r.status_code = status
    if text is None:
        r.text = json.dumps(body if body is not None else {})
        r.json.return_value = body if body is not None else {}
    else:
        r.text = text
        r.json.side_effect = ValueError("not JSON")
    return r


@override_settings(TCPA_USERNAME="tcpa-user", TCPA_PASSWORD="S3CRET-PASS", TCPA_MAX_RETRIES=2, TCPA_TYPE="all",
                   TCPA_URL="https://main.tcpa.test", TCPA_BACKUP_URL="https://backup.tcpa.test")
@mock.patch("apps.tcpa.client.time.sleep")
class ClientTests(SimpleTestCase):
    def client_with(self, *responses):
        session = mock.Mock()
        session.headers = {}
        session.post.side_effect = list(responses)
        return TcpaClient(session=session), session

    def test_small_list_request_and_real_answer(self, _sleep):
        client, session = self.client_with(_resp(body=REAL_MASS))
        answer = client.small_list(["9878987898", "2012325008", "6319796917"], sub_user="br-abc")
        self.assertEqual(len(answer.records), 3)
        call = session.post.call_args
        self.assertEqual(call.args[0], "https://main.tcpa.test/scrub/phones/")
        self.assertEqual(call.kwargs["auth"], ("tcpa-user", "S3CRET-PASS"))
        data = call.kwargs["data"]
        self.assertEqual(json.loads(data["phones"]), ["9878987898", "2012325008", "6319796917"])
        self.assertEqual((data["type"], data["small_list"], data["sub_user"]), ("all", "true", "br-abc"))

    def test_single_sends_the_name_in_the_body(self, _sleep):
        client, session = self.client_with(_resp(body=REAL_SINGLE_WITH_NAME))
        answer = client.single("2012325008", "John Smith")
        url, data = session.post.call_args.args[0], session.post.call_args.kwargs["data"]
        self.assertEqual(url, "https://main.tcpa.test/scrub/phone/")  # never in the URL (privacy)
        self.assertEqual(data, {"phone_number": "2012325008", "type": "all", "contact_name": "John Smith"})
        self.assertEqual(answer.records[2012325008].codes, ["federal_dnc", "state_dnc"])

    def test_queued_job_submit_and_result(self, _sleep):
        client, session = self.client_with(_resp(body=REAL_QUEUED), _resp(body=REAL_QUEUED), _resp(body=REAL_MASS))
        key, _ = client.submit(["9878987898", "2012325008", "6319796917"])
        self.assertEqual(key, "08f7397cc476ced0bd5eed5e2a80c667")
        self.assertNotIn("small_list", session.post.call_args.kwargs["data"])
        self.assertIsNone(client.result(key, 3)[0])  # still in TCPA's queue
        answer, _ = client.result(key, 3)
        self.assertEqual(len(answer.records), 3)
        self.assertEqual(session.post.call_args.args[0], "https://main.tcpa.test/scrub/phones/get/")
        self.assertEqual(session.post.call_args.kwargs["data"], {"key": key})

    def test_retries_then_backup_server_once(self, sleep):
        client, session = self.client_with(_resp(503), requests.ConnectionError("x"), _resp(502),
                                           _resp(body=REAL_SINGLE_GOOD))
        answer = client.single("9878987898")
        self.assertEqual((answer.server, answer.attempts), ("backup", 4))
        self.assertEqual(session.post.call_args.args[0], "https://backup.tcpa.test/scrub/phone/")
        self.assertEqual(sleep.call_count, 2)  # waits only between the 3 tries on the main server

    def test_credits_and_login_errors_are_not_retried(self, _sleep):
        client, session = self.client_with(_resp(200, body={"error": "You do not have enough credits"}))
        with self.assertRaises(TcpaCreditsError):
            client.single("9878987898")
        self.assertEqual(session.post.call_count, 1)
        forbidden = {"code": "rest_forbidden", "message": "Sorry, you are not allowed to do that.",
                     "data": {"status": 401}}
        client, session = self.client_with(_resp(401, body=forbidden))
        with self.assertRaises(TcpaAuthError):
            client.small_list(["9878987898"])
        self.assertEqual(session.post.call_count, 1)

    def test_other_errors(self, _sleep):
        client, session = self.client_with(_resp(400, text="bad request S3CRET-PASS"))
        with self.assertRaises(TcpaApiError) as ctx:
            client.single("9878987898")
        self.assertEqual(session.post.call_count, 1)
        self.assertNotIn("S3CRET-PASS", str(ctx.exception))
        for body in ({"error": "Invalid job key"}, {"status": "error"}):
            client, session = self.client_with(_resp(body=body))
            with self.subTest(body=body), self.assertRaises(TcpaApiError):
                client.result("nope")
            self.assertEqual(session.post.call_count, 1)

    def test_secrets_never_in_errors_or_logs(self, _sleep):
        err = requests.ConnectionError("failed https://tcpa-user:S3CRET-PASS@main.tcpa.test")
        client, session = self.client_with(err, err, err, err)
        with self.assertRaises(TcpaApiError) as ctx, self.assertLogs("apps.tcpa.client", "WARNING") as logs:
            client.single("9878987898")
        self.assertEqual(session.post.call_count, 4)  # 3 x main + 1 x backup
        for text in (str(ctx.exception), "\n".join(logs.output)):
            self.assertNotIn("S3CRET-PASS", text)
            self.assertNotIn("tcpa-user", text)

    def test_big_list_is_never_sent_twice(self, _sleep):
        """After a timeout / 502 TCPA may have queued it already: sending again could pay twice."""
        for failure in (requests.ReadTimeout("read timed out"), _resp(502)):
            client, session = self.client_with(failure)
            with self.subTest(failure=failure), self.assertRaises(TcpaApiError):
                client.submit(["9878987898"])
            self.assertEqual(session.post.call_count, 1)
        # surely not received (no connection / "too many requests"): safe to send again
        client, session = self.client_with(requests.ConnectTimeout("connect timed out"), _resp(429),
                                           _resp(body=REAL_QUEUED))
        self.assertEqual(client.submit(["9878987898"])[0], REAL_QUEUED["job_key"])
        self.assertEqual(session.post.call_count, 3)

    @override_settings(TCPA_PASSWORD="")
    def test_missing_login(self, _sleep):
        client, session = self.client_with()
        with self.assertRaises(TcpaAuthError):
            client.single("9878987898")
        session.post.assert_not_called()


# ======================================================================= with the database
def numbers(count, start=2012510400):
    return [f"{start + i}" for i in range(count)]


class TcpaTestCase(ScrubTestCase):
    WEBHOOK = "/api/v1/tcpa/webhook/"

    def setUp(self):
        super().setUp()
        checker = make_role("TCPA checker", ["scrub.tcpa"])
        for user in (self.emp, self.emp2, self.karachi_emp):
            give_role(user, checker)
        give_role(self.head, make_role("TCPA head", ["scrub.tcpa", "bla.usage.view"], position=BH))

    def webhook(self, body=None, *, secret="whsec-test", signature=None, raw=None):
        raw = raw if raw is not None else json.dumps(body).encode()
        if signature is None:
            signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.post(self.WEBHOOK, data=raw, content_type="application/json",
                                HTTP_X_WEBHOOK_SIGNATURE=signature)

    def tcpa_job(self, phones, **kw):
        return self.run_file_job(["phone", *phones], features=kw.pop("features", ("tcpa",)),
                                 user=kw.pop("user", self.emp), **kw)

    def job_as_admin(self, job):
        self.as_user(self.admin)
        return self.client.get(f"/api/v1/scrub/jobs/{job['id']}/").data

    def kinds(self):
        return [kind for kind, _ in self.tcpa.calls]


class SingleSearchTests(TcpaTestCase):
    def test_bad_number_saved_forever_then_from_database(self):
        self.tcpa.codes["2012325008"] = ["federal_dnc", "state_dnc", "state_dnc"]
        res = self.single("(201) 232-5008", user=self.emp, features=["tcpa"])
        self.assertEqual(res.status_code, 200, res.data)
        check = res.data["result"]["checks"]["tcpa"]
        self.assertEqual(res.data["result"]["final_status"], "flagged")
        self.assertEqual((check["status"], check["reason"]), ("flagged", "Federal DNC | State DNC"))
        self.assertNotIn("from_database", check)  # cost info hidden without bla.usage.view
        self.assertEqual(self.tcpa.calls, [("single", ["2012325008"])])
        with connection.cursor() as cur:  # pretend it is one year old: bad numbers never expire
            cur.execute("UPDATE tcpa_litigatorflagged SET checked_at = now() - interval '365 days'")
        res = self.single("2012325008", user=self.admin, features=["tcpa"], branch=str(self.lahore.pk))
        self.assertTrue(res.data["result"]["checks"]["tcpa"]["from_database"])
        self.assertEqual(res.data["result"]["checks"]["tcpa"]["reason"], "Federal DNC | State DNC")
        self.assertEqual(len(self.tcpa.calls), 1)  # database first: no second paid call

    def test_federal_dnc_only_is_good_and_kept_7_days(self):
        self.tcpa.codes["2012325009"] = ["federal_dnc"]
        res = self.single("2012325009", user=self.emp, features=["tcpa"])
        self.assertEqual(res.data["result"]["final_status"], "clean")
        self.assertEqual(res.data["result"]["checks"]["tcpa"]["reason"], "Federal DNC")
        self.single("2012325009", user=self.emp, features=["tcpa"])
        self.assertEqual(len(self.tcpa.calls), 1)  # inside 7 days: from the database
        with connection.cursor() as cur:  # pretend the good answer is 8 days old
            old = timezone.now() - dt.timedelta(days=8)
            cur.execute("DELETE FROM tcpa_litigatorclean")
            cur.execute("INSERT INTO tcpa_litigatorclean (checked_on, phone, checked_at) VALUES (%s, 2012325009, %s)",
                        [timezone.localdate(old), old])
        self.single("2012325009", user=self.emp, features=["tcpa"])
        self.assertEqual(len(self.tcpa.calls), 2)  # older than 7 days: asked again

    def name_search(self, phone, name, user=None):
        res = self.single(phone, user=user or self.head, features=["tcpa"], contact_name=name)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def test_search_by_name_and_number_database_first(self):
        self.tcpa.codes["2012325008"] = ["state_dnc", "federal_dnc"]
        self.single("2012325008", user=self.emp, features=["tcpa"])  # saved for the number
        # this name was never searched with this number -> TCPA, with the name
        data = self.name_search("2012325008", "  John   Smith ")
        self.assertEqual(self.tcpa.names, ["", "John Smith"])
        self.assertEqual(len(self.tcpa.calls), 2)
        check = data["result"]["checks"]["tcpa"]
        self.assertEqual(check, {"status": "flagged", "reason": "Federal DNC | State DNC", "from_database": False})
        self.assertEqual(data["result"]["contact_name"], "John Smith")
        self.assertEqual(data["job"]["contact_name"], "John Smith")
        self.assertEqual(ScrubJob.objects.get(pk=data["job"]["id"]).contact_name, "John Smith")
        # the same number + name again (capitals / spaces do not matter) -> database, free
        data = self.name_search("(201) 232-5008", "JOHN smith", user=self.emp2)
        self.assertEqual(len(self.tcpa.calls), 2)
        self.assertEqual(data["result"]["checks"]["tcpa"]["reason"], "Federal DNC | State DNC")
        self.assertEqual(data["result"]["contact_name"], "JOHN smith")  # shown as this user typed it
        self.assertTrue(self.name_search("2012325008", "john smith")["result"]["checks"]["tcpa"]["from_database"])
        # another name, or the name with another number -> TCPA
        self.name_search("2012325008", "Jane Doe")
        self.name_search("2012325009", "John Smith")
        self.assertEqual(self.tcpa.names, ["", "John Smith", "Jane Doe", "John Smith"])
        saved = set(TcpaNameSearch.objects.values_list("phone", "name_key", "status"))
        self.assertEqual(saved, {(2012325008, "john smith", F), (2012325008, "jane doe", F),
                                 (2012325009, "john smith", C)})
        # a name answer is saved for the number too: a number-only search is free
        self.assertTrue(self.single("2012325009", user=self.head, features=["tcpa"])
                        .data["result"]["checks"]["tcpa"]["from_database"])
        self.assertEqual(len(self.tcpa.calls), 4)
        res = self.single("2012325008", user=self.emp, features=["tcpa"], contact_name="x" * 151)
        self.assertEqual(res.status_code, 400)

    def test_name_answers_good_7_days_bad_forever(self):
        self.tcpa.codes["2012325008"] = ["tcpa"]
        self.tcpa.codes["2012325009"] = ["federal_dnc"]
        self.name_search("2012325008", "John Smith")
        self.name_search("2012325009", "John Smith")
        TcpaNameSearch.objects.filter(phone=2012325008).update(checked_at=timezone.now() - dt.timedelta(days=365))
        TcpaNameSearch.objects.filter(phone=2012325009).update(checked_at=timezone.now() - dt.timedelta(days=8))
        bad = self.name_search("2012325008", "John Smith")["result"]["checks"]["tcpa"]
        self.assertEqual((bad["status"], bad["reason"], bad["from_database"]), ("flagged", "TCPA", True))
        self.assertEqual(len(self.tcpa.calls), 2)  # bad: forever from the database
        good = self.name_search("2012325009", "John Smith")["result"]["checks"]["tcpa"]
        self.assertEqual((good["status"], good["from_database"]), ("clean", False))
        self.assertEqual(len(self.tcpa.calls), 3)  # good, 8 days old: asked again ...
        row = TcpaNameSearch.objects.get(phone=2012325009)
        self.assertGreater(row.checked_at, timezone.now() - dt.timedelta(minutes=1))  # ... and renewed
        self.assertEqual(TcpaNameSearch.objects.count(), 2)

    def test_number_only_answer_saves_the_name_tcpa_gives(self):
        self.tcpa.codes["7276089538"] = ["tcpa", "state_dnc", "federal_dnc"]
        self.tcpa.extra["7276089538"] = {"first_name": "John", "middle_name": "", "last_name": "Vitorino",
                                         "name": "John Vitorino"}
        check = self.single("7276089538", user=self.emp, features=["tcpa"]).data["result"]["checks"]["tcpa"]
        self.assertEqual(check, {"status": "flagged", "reason": "TCPA | Federal DNC | State DNC"})  # name not shown
        row = TcpaNameSearch.objects.get()
        self.assertEqual((row.phone, row.name_key, row.status, row.reason.code, row.source),
                         (7276089538, "john vitorino", F, "TCPA | Federal DNC | State DNC", NameSource.TCPA_ANSWER))
        # later: that number + that name -> database, free
        data = self.name_search("(727) 608-9538", "JOHN  vitorino")
        self.assertEqual(data["result"]["checks"]["tcpa"],
                         {"status": "flagged", "reason": "TCPA | Federal DNC | State DNC", "from_database": True})
        self.assertEqual(len(self.tcpa.calls), 1)
        # another name -> TCPA; only the TYPED name is saved (TCPA writes the sent name back into its answer)
        self.name_search("7276089538", "Jane Doe")
        self.assertEqual(len(self.tcpa.calls), 2)
        self.assertEqual(set(TcpaNameSearch.objects.values_list("name_key", "source")),
                         {("john vitorino", NameSource.TCPA_ANSWER), ("jane doe", NameSource.SEARCH)})

    def test_good_answer_is_never_saved_under_a_name(self):
        self.tcpa.codes["2012325009"] = ["federal_dnc"]
        self.tcpa.extra["2012325009"] = {"name": "John Vitorino"}  # (TCPA sends no name with a good answer)
        self.tcpa.extra["9878987898"] = {"name": "John Vitorino"}
        self.single("2012325009", user=self.emp, features=["tcpa"])
        self.single("9878987898", user=self.emp, features=["tcpa"])
        self.assertFalse(TcpaNameSearch.objects.exists())
        self.name_search("2012325009", "John Vitorino")  # so this still asks TCPA
        self.assertEqual(len(self.tcpa.calls), 3)

    def test_failed_name_search_is_not_saved(self):
        self.tcpa.fail = True
        res = self.single("2012325008", user=self.emp, features=["tcpa"], contact_name="John Smith")
        self.assertEqual(res.status_code, 503)
        self.assertFalse(TcpaNameSearch.objects.exists())
        self.tcpa.fail = False
        self.name_search("2012325008", "John Smith")
        self.assertEqual(len(self.tcpa.calls), 2)  # an error is never remembered: asked again

    def test_name_search_table_rules(self):
        code = TcpaCode.objects.create(kind="reason", code="TCPA")
        now = timezone.now()
        TcpaNameSearch.objects.create(phone=2012325008, name_key="john smith", status=F, reason=code,
                                      source=NameSource.SEARCH, checked_at=now)
        bad_rows = [
            {"phone": 2012325008, "name_key": "john smith", "status": C},  # number + name only once
            {"phone": 2012325008, "name_key": "", "status": C},             # a name is required
            {"phone": 2012325008, "name_key": "x", "status": CheckStatus.ERROR},  # errors are never saved
            {"phone": 10 ** 10, "name_key": "x", "status": C},              # 10 digits at most
            {"phone": 2012325008, "name_key": "x", "status": C, "source": 9},  # known sources only
        ]
        for row in bad_rows:
            with self.subTest(row=row), self.assertRaises(IntegrityError), transaction.atomic():
                TcpaNameSearch.objects.create(checked_at=now, **{"source": NameSource.SEARCH, **row})
        self.assertEqual(name_key("  José   ÁLVAREZ "), "josé álvarez")
        self.assertEqual(len(name_key("y" * 200)), 150)

    def test_only_status_and_reason_are_shown(self):
        self.tcpa.codes["7276089538"] = ["tcpa"]  # TCPA's extra fields are ignored (decision 2026-12-05)
        self.tcpa.extra["7276089538"] = {"phone_type": "Mobile", "phone_status": "TCPA Attorney",
                                         "case_title": "Doe v. Acme", "multiple_cases": "1", "name": "Jane Doe"}
        check = self.single("7276089538", user=self.emp, features=["tcpa"]).data["result"]["checks"]["tcpa"]
        self.assertEqual(check, {"status": "flagged", "reason": "TCPA"})

    def test_unclear_answer_is_bad(self):
        self.tcpa.extra["2015550123"] = {"clean": 0, "is_bad_number": True}  # bad, but no reason given
        res = self.single("2015550123", user=self.emp, features=["tcpa"])
        self.assertEqual(res.data["result"]["final_status"], "flagged")
        self.assertEqual(res.data["result"]["checks"]["tcpa"]["reason"], "Unclear answer")

    def test_api_down(self):
        self.tcpa.fail = True
        res = self.single("2012325008", user=self.emp, features=["tcpa"])
        self.assertEqual(res.status_code, 503)
        call = TcpaApiCall.objects.get()
        self.assertEqual((call.success, call.kind, call.http_status, call.attempts, call.branch_id),
                         (False, CallKind.SINGLE, 503, 4, self.lahore.pk))
        self.tcpa.fail = False
        self.assertEqual(self.single("2012325008", user=self.emp, features=["tcpa"]).status_code, 200)

    def test_permissions_and_blacklist_not_ready(self):
        self.assertEqual(self.single("2012325008", user=self.no_feature, features=["tcpa"]).status_code, 403)
        res = self.single("2012325008", user=self.admin, features=["tcpa_blacklist"], branch=str(self.lahore.pk))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["error"]["code"], "feature_not_available")  # waits for the new API key
        self.assertEqual(res.data["error"]["details"]["features"], ["tcpa_blacklist"])
        self.assertEqual(self.tcpa.calls, [])

    def test_bla_and_tcpa_together(self):
        self.tcpa.codes["2012325008"] = ["federal_dnc", "state_dnc"]
        res = self.single("2012325008", user=self.emp, features=["bla", "tcpa"])
        checks = res.data["result"]["checks"]
        self.assertEqual((checks["bla"]["status"], checks["tcpa"]["status"]), ("clean", "flagged"))
        self.assertEqual(res.data["result"]["final_status"], "flagged")  # bad in one check = bad


class FileTests(TcpaTestCase):
    def test_small_lists_one_request_per_part_then_database(self):
        phones = numbers(6)
        self.tcpa.codes[phones[1]] = ["tcpa", "federal_dnc"]
        self.tcpa.codes[phones[2]] = ["federal_dnc"]
        job = self.tcpa_job(phones)
        self.assertEqual((job["status"], job["processed_count"], job["flagged_count"], job["clean_count"]),
                         ("completed", 6, 1, 5))
        self.assertEqual(self.kinds(), ["small_list", "small_list"])  # 2 parts -> 2 requests
        self.assertEqual([len(p) for _, p in self.tcpa.calls], [3, 3])
        self.tcpa.calls.clear()
        job = self.job_as_admin(self.tcpa_job(phones))  # same numbers again
        self.assertEqual(self.tcpa.calls, [])  # everything from the database
        self.assertEqual((job["from_cache_count"], job["from_api_count"]), (6, 0))

    def test_big_parts_use_the_tcpa_queue(self):
        phones = numbers(10)
        self.tcpa.codes[phones[0]] = ["federal_dnc", "dnc_complainers", "state_dnc"]
        self.tcpa.pending_polls = 2  # "in_queue" twice, then the result
        job = self.job_as_admin(self.tcpa_job(phones))
        self.assertEqual((job["status"], job["flagged_count"], job["clean_count"]), ("completed", 1, 9))
        self.assertEqual(self.kinds(), ["submit", "submit"])  # 10 numbers -> 2 parts of 5 -> 2 TCPA jobs
        self.assertEqual(len(self.tcpa.polls), 4)  # 2 x "in queue" + 2 results
        self.assertEqual(set(TcpaRemoteJob.objects.values_list("state", flat=True)), {RemoteState.FETCHED})
        self.assertEqual((job["from_cache_count"], job["from_api_count"]), (0, 10))
        logged = list(TcpaApiCall.objects.values_list("kind", "numbers_sent"))
        self.assertEqual(sorted(n for k, n in logged if k == CallKind.BIG_LIST), [5, 5])
        self.assertEqual(sum(1 for k, _ in logged if k == CallKind.RESULT), 4)

    @override_settings(TCPA_WEBHOOK_SECRET="whsec-test", TCPA_POLL_SECONDS_WITH_WEBHOOK=3600,
                       TCPA_JOB_MAX_WAIT_MINUTES=1)
    def test_webhook_wakes_the_waiting_part(self):
        """With a webhook the safety-net poll is hourly here: only the webhook can finish the job."""
        self.tcpa.pending_polls = 1  # the first poll (right after submitting): still in the queue

        def tcpa_finishes(job_key):  # ... and TCPA calls our webhook
            if len(self.tcpa.polls) == 1:
                res = self.webhook({"job_key": job_key, "status": "result_ready"})
                self.assertEqual(res.status_code, 200)

        self.tcpa.on_poll = tcpa_finishes
        job = self.tcpa_job(numbers(10))
        self.assertEqual((job["status"], job["processed_count"], job["error_count"]), ("completed", 10, 0))
        self.assertEqual(len(self.tcpa.polls), 3)  # part 1: queue + result, part 2: result
        self.assertTrue(all(r.webhook_at for r in TcpaRemoteJob.objects.filter(job_key="job0001")))

    def test_webhook_error_fails_that_part(self):
        self.tcpa.pending_polls = 1
        with override_settings(TCPA_WEBHOOK_SECRET="whsec-test"):
            self.tcpa.on_poll = lambda key: self.webhook({"job_key": key, "status": "error"})
            job = self.tcpa_job(numbers(10))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["error_count"], 5)  # part 1 failed at TCPA, part 2 fine
        failed = TcpaRemoteJob.objects.get(state=RemoteState.FAILED)
        self.assertEqual(failed.error, "TCPA webhook status: error")

    @override_settings(TCPA_JOB_MAX_WAIT_MINUTES=0)
    def test_waited_too_long(self):
        job = self.tcpa_job(numbers(10))
        self.assertEqual((job["status"], job["error_count"]), ("completed", 10))
        self.assertEqual(set(TcpaRemoteJob.objects.values_list("error", flat=True)), {"Waited too long."})

    def test_cancel_while_waiting(self):
        self.tcpa.pending_polls = 100
        self.tcpa.on_poll = lambda key: ScrubJob.objects.update(status=JobStatus.CANCELLED)
        job = self.tcpa_job(numbers(10))
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual((self.kinds(), len(self.tcpa.polls)), (["submit"], 1))  # stopped right away

    def _start_by_hand(self, phones):
        self.as_user(self.emp)
        up = self.upload(csv_upload(phones))
        job_id = self.client.post("/api/v1/scrub/jobs/", {"file": up.data["id"], "phone_column": 0,
                                                          "features": ["tcpa"]}, format="json").data["id"]
        parts = pipeline.clean_job(job_id)  # on_commit not run: the steps are driven by hand
        return job_id, parts[0][1], parts[0][2]

    def test_restarted_part_waits_for_the_same_tcpa_job(self):
        job_id, low, high = self._start_by_hand(numbers(10))

        def worker_dies(_key):
            raise RuntimeError("worker died")

        self.tcpa.on_poll = worker_dies
        with self.assertRaises(RuntimeError):
            pipeline.check_shard(job_id, low, high)  # submitted to TCPA, then the worker died
        remote = TcpaRemoteJob.objects.get()
        self.assertEqual((self.kinds(), remote.state), (["submit"], RemoteState.QUEUED))
        self.tcpa.on_poll = None
        pipeline.check_shard(job_id, low, high)  # Celery runs the part again
        self.assertEqual(self.kinds(), ["submit"])  # the SAME TCPA job: not submitted (paid) again
        remote.refresh_from_db()
        self.assertEqual(remote.state, RemoteState.FETCHED)
        self.assertEqual(ScrubJob.objects.get(pk=job_id).processed_count, 5)

    def test_crash_after_the_answer_never_pays_twice(self):
        job_id, low, high = self._start_by_hand(numbers(10))
        with mock.patch.object(pipeline, "_save_batch", side_effect=RuntimeError("worker died")):
            with self.assertRaises(RuntimeError):
                pipeline.check_shard(job_id, low, high)  # answer fetched + saved, then crash
        paid = list(self.tcpa.calls)
        self.assertEqual(len(paid), 1)
        pipeline.check_shard(job_id, low, high)
        self.assertEqual(self.tcpa.calls, paid)  # nothing paid again
        self.assertEqual(ScrubJob.objects.get(pk=job_id).processed_count, 5)

    def test_bla_and_tcpa_in_one_file(self):
        phones = numbers(6)
        self.bla.bad[phones[0]] = "litigator"
        self.tcpa.codes[phones[1]] = ["tcpa"]
        self.tcpa.codes[phones[2]] = ["federal_dnc"]
        self.tcpa_job(phones, features=("tcpa",))  # TCPA answers saved, BLA not yet
        job = self.job_as_admin(self.tcpa_job(phones, features=("bla", "tcpa")))
        self.assertEqual((job["flagged_count"], job["clean_count"]), (2, 4))
        # BLA was paid for every number -> every number counts as "from API"
        self.assertEqual((job["from_cache_count"], job["from_api_count"]), (0, 6))
        self.assertEqual(len(self.tcpa.calls), 2)  # only the first (TCPA-only) job asked TCPA
        job = self.job_as_admin(self.tcpa_job(phones, features=("bla", "tcpa")))
        self.assertEqual((job["from_cache_count"], job["from_api_count"]), (6, 0))

        _res, rows = self.download(job["id"], "all")
        header = rows[0]
        self.assertEqual(header, ["phone", "final_status", "bla_status", "bla_reason", "bla_country",
                                  "tcpa_status", "tcpa_reason"])
        by_phone = {r[0]: dict(zip(header, r)) for r in rows[1:]}
        self.assertEqual(len(by_phone), 6)
        self.assertEqual((by_phone[phones[0]]["final_status"], by_phone[phones[0]]["bla_status"],
                          by_phone[phones[0]]["tcpa_status"]), ("flagged", "flagged", "clean"))
        self.assertEqual((by_phone[phones[1]]["tcpa_status"], by_phone[phones[1]]["tcpa_reason"]), ("flagged", "TCPA"))
        self.assertEqual((by_phone[phones[2]]["tcpa_status"], by_phone[phones[2]]["tcpa_reason"]),
                         ("clean", "Federal DNC"))


class WebhookTests(TcpaTestCase):
    def remote(self, key, state=RemoteState.QUEUED):
        if not hasattr(self, "_job_id"):
            self._job_id = self.single("9878987898", user=self.emp, features=["tcpa"]).data["job"]["id"]
        return TcpaRemoteJob.objects.create(job_key=key, scrub_job_id=self._job_id, request_hash=key, numbers=5,
                                            state=state)

    def test_not_set_up_means_404(self):
        self.assertEqual(self.webhook({"job_key": "x", "status": "result_ready"}).status_code, 404)

    @override_settings(TCPA_WEBHOOK_SECRET="whsec-test")
    def test_signature_is_required(self):
        body = {"job_key": "x", "status": "result_ready"}
        with self.assertLogs("security", "WARNING"):
            self.assertEqual(self.webhook(body, signature="").status_code, 401)
            self.assertEqual(self.webhook(body, secret="wrong-secret").status_code, 401)
            self.assertEqual(self.webhook(body, signature="sha256=éé").status_code, 401)  # junk, not 500
        raw = json.dumps(body).encode()
        good = "sha256=" + hmac.new(b"whsec-test", raw, hashlib.sha256).hexdigest()
        self.assertEqual(self.webhook(raw=raw + b" ", signature=good).status_code, 401)  # body changed
        self.assertEqual(self.webhook(raw=raw, signature=good.upper().replace("SHA256=", "sha256=")).status_code, 200)

    @override_settings(TCPA_WEBHOOK_SECRET="whsec-test")
    def test_tcpa_test_button(self):
        res = self.webhook({"job_key": "test", "status": "test"})
        self.assertEqual((res.status_code, res.json()), (200, {"ok": True, "test": True}))

    @override_settings(TCPA_WEBHOOK_SECRET="whsec-test")
    def test_marks_only_waiting_jobs(self):
        ready, failed, other = self.remote("key-a"), self.remote("key-b"), self.remote("key-c")
        done = self.remote("key-d", state=RemoteState.FETCHED)
        for key, status in (("key-a", "result_ready"), ("key-b", "error"), ("key-c", "something_new"),
                            ("key-d", "result_ready"), ("unknown-key", "result_ready")):
            res = self.webhook({"job_key": key, "status": status})
            self.assertEqual((res.status_code, res.json()), (200, {"ok": True}))
        for obj in (ready, failed, other, done):
            obj.refresh_from_db()
        self.assertEqual(ready.state, RemoteState.READY)
        self.assertIsNotNone(ready.webhook_at)
        self.assertEqual((failed.state, failed.error), (RemoteState.FAILED, "TCPA webhook status: error"))
        self.assertEqual(other.state, RemoteState.QUEUED)  # unknown status: ignored
        self.assertEqual(done.state, RemoteState.FETCHED)  # already handled: unchanged

    @override_settings(TCPA_WEBHOOK_SECRET="whsec-test")
    def test_bad_bodies(self):
        self.assertEqual(self.webhook(raw=b"not json").status_code, 400)
        self.assertEqual(self.webhook(raw=b"[1, 2]").status_code, 400)


class UsageAndMaintenanceTests(TcpaTestCase):
    def test_usage_counts_paid_requests_only(self):
        self.tcpa.pending_polls = 1
        self.tcpa_job(numbers(10))  # 2 big lists + 3 free result polls
        self.single("9878987898", user=self.emp, features=["tcpa"])  # 1 single
        self.as_user(self.head)
        data = self.client.get("/api/v1/tcpa/usage/").data
        self.assertEqual(data["totals"], {"calls": 3, "numbers_sent": 11, "failed_calls": 0})
        self.as_user(self.admin)
        other = self.client.get("/api/v1/tcpa/usage/", {"branch": str(self.karachi.pk)}).data
        self.assertEqual(other["totals"]["calls"], 0)  # per branch
        self.as_user(self.emp)
        self.assertEqual(self.client.get("/api/v1/tcpa/usage/").status_code, 403)
        self.as_user(self.head)
        self.assertEqual(self.client.get("/api/v1/tcpa/usage/", {"days": "x"}).status_code, 400)

    def test_partitions_and_cleanup(self):
        maintain_partitions()
        days = [d for _, d in day_partitions("tcpa_litigatorclean")]
        self.assertIn(timezone.localdate() + dt.timedelta(days=7), days)
        self.assertGreaterEqual(min(days), timezone.localdate() - dt.timedelta(days=8))

        self.tcpa_job(numbers(10))
        TcpaApiCall.objects.filter(kind=CallKind.BIG_LIST).update(created_at=timezone.now() - dt.timedelta(days=91))
        TcpaRemoteJob.objects.filter(job_key="job0001").update(submitted_at=timezone.now() - dt.timedelta(days=31))
        old = timezone.now() - dt.timedelta(days=8)
        s = NameSource.SEARCH
        TcpaNameSearch.objects.bulk_create([
            TcpaNameSearch(phone=2012325001, name_key="old good", status=C, source=s, checked_at=old),  # deleted
            TcpaNameSearch(phone=2012325002, name_key="old bad", status=F, source=s, checked_at=old),   # kept
            TcpaNameSearch(phone=2012325003, name_key="new good", status=C, source=s, checked_at=timezone.now()),
        ])
        self.assertEqual(cleanup(batch=1), {"api_calls": 2, "remote_jobs": 1, "name_searches": 1})
        self.assertEqual(cleanup(), {"api_calls": 0, "remote_jobs": 0, "name_searches": 0})
        self.assertEqual(set(TcpaNameSearch.objects.values_list("name_key", flat=True)), {"old bad", "new good"})

    @staticmethod
    def sql_of(queryset):
        return queryset.query.sql_with_params()

    def test_big_table_queries_use_indexes(self):
        def plan(sql, args):
            with connection.cursor() as cur:
                cur.execute("SET LOCAL enable_seqscan = off")
                cur.execute("EXPLAIN " + sql, args)
                return "\n".join(r[0] for r in cur.fetchall())

        plans = [
            plan("SELECT phone FROM tcpa_litigatorflagged WHERE phone = ANY(%s)", [[2012325008, 2012325009]]),
            plan("SELECT phone FROM tcpa_litigatorclean WHERE phone = ANY(%s) AND checked_on >= %s",
                 [[2012325008], timezone.localdate() - dt.timedelta(days=7)]),
            plan(*self.sql_of(TcpaNameSearch.objects.filter(phone__in=[2012325008], name_key="john smith")
                              .values_list("status", "reason_id"))),
            plan(*self.sql_of(TcpaNameSearch.objects.filter(status=C, checked_at__lt=timezone.now())
                              .values_list("pk"))),  # cleanup
        ]
        for text in plans:
            with self.subTest(plan=text[:200]):
                self.assertIn("Index", text)
                self.assertNotIn("Seq Scan", text)
        one = plan("SELECT * FROM tcpa_litigatorflagged WHERE phone = %s", [2012325008])
        self.assertEqual(len(set(re.findall("tcpa_litigatorflagged_h[0-9]+", one))), 1)  # 1 of 32 parts
