"""
TCPA Litigator tables (plan 04, section 6).

Small tables (normal Django models):
    TcpaCode        reason texts ("Federal DNC | State DNC") -> 2-byte ids
    TcpaApiCall     every paid request (usage page, troubleshooting), kept 90 days
    TcpaRemoteJob   TCPA big-list jobs: the job_key is saved the moment TCPA gives it, so a
                    restarted worker keeps polling the SAME job and never pays twice
    TcpaNameSearch  answers per number + name: the same number + name is answered from the database
                    next time. Saved by a name + number search, and by a number-only search that
                    comes back BAD with the person's name (litigator numbers)

Big tables (made by SQL in migration 0002, `managed = False`):
    TcpaLitigatorFlagged  bad numbers, forever       (hash partitioned by phone)
    TcpaLitigatorClean    good numbers, 7 days       (day partitions -> drop = instant delete)

Only STATUS + REASON are kept (decision 2026-12-05). TCPA's other fields (phone type, phone
status, case title, name) are not used; the reason text holds every status code of the answer.
No Data Bank for TCPA (decision).
"""
from django.contrib.postgres.indexes import BrinIndex
from django.db import models
from django.db.models import Q

from apps.scrub.models import CheckStatus

HASH_PARTS = 32
NAME_KEY_LENGTH = 150


class CodeKind(models.TextChoices):
    REASON = "reason", "Reason text"  # "Federal DNC | State DNC" (one id per combination)


class TcpaCode(models.Model):
    id = models.SmallAutoField(primary_key=True)
    kind = models.CharField(max_length=12, choices=CodeKind.choices)
    code = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kind", "code"], name="tcpacode_kind_code_unique"),
            models.CheckConstraint(condition=Q(kind__in=CodeKind.values), name="tcpacode_kind_valid"),
            models.CheckConstraint(condition=~Q(code=""), name="tcpacode_code_not_blank"),
        ]

    def __str__(self):
        return f"{self.kind}: {self.code}"


class CallKind(models.IntegerChoices):
    SINGLE = 1, "single"          # POST /scrub/phone/
    SMALL_LIST = 2, "small_list"  # POST /scrub/phones/ small_list=true (up to 3,000)
    BIG_LIST = 3, "big_list"      # POST /scrub/phones/ -> job_key
    RESULT = 4, "result"          # POST /scrub/phones/get/ (polling / after webhook)


class TcpaApiCall(models.Model):
    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    branch = models.ForeignKey("branches.Branch", on_delete=models.PROTECT, null=True, related_name="+")
    job = models.ForeignKey("scrub.ScrubJob", on_delete=models.SET_NULL, null=True, related_name="+")
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    kind = models.SmallIntegerField(choices=CallKind.choices)
    numbers_sent = models.PositiveIntegerField(default=0)  # 0 for result polls (nothing new is paid)
    attempts = models.PositiveSmallIntegerField(default=1)
    http_status = models.PositiveSmallIntegerField(null=True)
    duration_ms = models.PositiveIntegerField(default=0)
    success = models.BooleanField()
    server = models.CharField(max_length=10, default="main")  # main / backup
    job_key = models.CharField(max_length=64, blank=True, default="")
    error = models.CharField(max_length=255, blank=True, default="")  # password is never in here

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=CallKind.values), name="tcpaapicall_kind_valid"),
        ]
        indexes = [
            BrinIndex(fields=["created_at"], name="tcpaapicall_created_brin"),
            models.Index(fields=["branch", "created_at"], name="tcpaapicall_branch_created_idx"),
        ]


class RemoteState(models.TextChoices):
    QUEUED = "queued", "In TCPA's queue"
    READY = "ready", "Result ready (webhook)"
    FETCHED = "fetched", "Result fetched + saved"
    FAILED = "failed", "Failed"


class TcpaRemoteJob(models.Model):
    """A big-list job at TCPA. `request_hash` identifies exactly which numbers were sent, so the
    same numbers are never submitted twice - a restarted part finds its job here."""

    id = models.BigAutoField(primary_key=True)
    job_key = models.CharField(max_length=64, unique=True)
    scrub_job = models.ForeignKey("scrub.ScrubJob", on_delete=models.PROTECT, related_name="+")
    request_hash = models.CharField(max_length=64)
    numbers = models.PositiveIntegerField()
    state = models.CharField(max_length=8, choices=RemoteState.choices, default=RemoteState.QUEUED)
    error = models.CharField(max_length=255, blank=True, default="")
    submitted_at = models.DateTimeField(auto_now_add=True)
    webhook_at = models.DateTimeField(null=True, blank=True)
    last_polled_at = models.DateTimeField(null=True, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(state__in=RemoteState.values), name="tcparemotejob_state_valid"),
            models.CheckConstraint(condition=Q(numbers__gt=0), name="tcparemotejob_numbers_positive"),
            models.UniqueConstraint(fields=["scrub_job", "request_hash"], name="tcparemotejob_job_request_unique"),
        ]
        indexes = [models.Index(fields=["state", "submitted_at"], name="tcparemotejob_state_idx")]

    def __str__(self):
        return f"TCPA job {self.job_key} ({self.state})"


def name_key(name) -> str:
    """How a contact name is matched: lower case, single spaces ("  John   SMITH " -> "john smith").
    Any other difference (spelling, dots, word order) counts as another name -> asked from TCPA."""
    return " ".join(str(name or "").split()).casefold()[:NAME_KEY_LENGTH]


class NameSource(models.IntegerChoices):
    SEARCH = 1, "Name + number search"
    TCPA_ANSWER = 2, "Name in TCPA's answer"  # number-only search of a litigator number, bad answer


class TcpaNameSearch(models.Model):
    """One answer for a number + name (decisions 2026-12-05). Same keep rule as numbers:
    bad -> forever, good -> TCPA_CLEAN_DAYS (deleted by the daily cleanup). Only single searches
    save rows (files never carry a name), so this table stays small."""

    id = models.BigAutoField(primary_key=True)
    phone = models.BigIntegerField()
    name_key = models.CharField(max_length=NAME_KEY_LENGTH)  # see name_key()
    status = models.SmallIntegerField(choices=[(CheckStatus.CLEAN, "clean"), (CheckStatus.FLAGGED, "flagged")])
    reason = models.ForeignKey(TcpaCode, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    source = models.SmallIntegerField(choices=NameSource.choices)
    checked_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["phone", "name_key"], name="tcpanamesearch_phone_name_unique"),
            models.CheckConstraint(condition=Q(status__in=[CheckStatus.CLEAN, CheckStatus.FLAGGED]),
                                   name="tcpanamesearch_status_valid"),
            models.CheckConstraint(condition=Q(source__in=NameSource.values), name="tcpanamesearch_source_valid"),
            models.CheckConstraint(condition=Q(phone__gte=0, phone__lte=9_999_999_999),
                                   name="tcpanamesearch_phone_valid"),
            models.CheckConstraint(condition=~Q(name_key=""), name="tcpanamesearch_name_not_blank"),
        ]
        indexes = [  # daily cleanup of old GOOD answers
            models.Index(fields=["checked_at"], condition=Q(status=CheckStatus.CLEAN),
                         name="tcpanamesearch_clean_idx"),
        ]

    def __str__(self):
        return f"{self.phone:010d} + {self.name_key}"


# ----------------------------------------------------------------------- big tables (SQL)
class TcpaLitigatorFlagged(models.Model):
    phone = models.BigIntegerField(primary_key=True)
    reason_id = models.SmallIntegerField(null=True)
    checked_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "tcpa_litigatorflagged"


class TcpaLitigatorClean(models.Model):
    pk = models.CompositePrimaryKey("phone", "checked_on")
    phone = models.BigIntegerField()
    checked_on = models.DateField()
    reason_id = models.SmallIntegerField(null=True)  # "Federal DNC" or empty
    checked_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "tcpa_litigatorclean"
