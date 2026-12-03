"""
BLA tables (plan 03, section 5.2).

Small tables (normal Django models):
    BlaReason, BlaCountry  - code lookup tables (2-byte ids instead of repeated text)
    BlaApiCall             - every paid API call (cost + troubleshooting), kept 90 days

Big tables (made by SQL in migration 0002, `managed = False`):
    BlaFlaggedNumber  - bad numbers, forever          (hash partitioned by phone)
    BlaCleanNumber    - good numbers, 7 days          (day partitions -> drop = instant delete)
    BlaDataBank       - ONE combined Data Bank        (hash partitioned, never deleted)
    BlaBranchNumber   - which branch checked which number (hash partitioned, never deleted)
    BlaBankCounter    - counts for the Data Bank screen (no COUNT(*) on big tables)
"""
import uuid

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import BrinIndex
from django.db import models
from django.db.models import Q

from apps.scrub.storage import private_storage

# Counter scope for Company Admin totals (whole company). Branch scopes use the branch id.
COMPANY_SCOPE = uuid.UUID(int=0)
HASH_PARTS = 32


class BankStatus(models.IntegerChoices):
    CLEAN = 1, "clean"
    FLAGGED = 2, "flagged"


class BlaReason(models.Model):
    id = models.SmallAutoField(primary_key=True)
    code = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=~Q(code=""), name="blareason_code_not_blank")]

    def __str__(self):
        return self.code


class BlaCountry(models.Model):
    id = models.SmallAutoField(primary_key=True)
    code = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "BLA countries"
        constraints = [models.CheckConstraint(condition=~Q(code=""), name="blacountry_code_not_blank")]

    def __str__(self):
        return self.code


class ApiCallKind(models.IntegerChoices):
    BULK = 1, "bulk"
    SINGLE = 2, "single"


class BlaApiCall(models.Model):
    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    branch = models.ForeignKey("branches.Branch", on_delete=models.PROTECT, null=True, related_name="+")
    job = models.ForeignKey("scrub.ScrubJob", on_delete=models.SET_NULL, null=True, related_name="+")
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, related_name="+")
    kind = models.SmallIntegerField(choices=ApiCallKind.choices)
    numbers_sent = models.PositiveIntegerField()
    attempts = models.PositiveSmallIntegerField(default=1)
    http_status = models.PositiveSmallIntegerField(null=True)
    duration_ms = models.PositiveIntegerField(default=0)
    success = models.BooleanField()
    error = models.CharField(max_length=255, blank=True, default="")  # API key is never in here

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=ApiCallKind.values), name="blaapicall_kind_valid"),
            models.CheckConstraint(condition=Q(numbers_sent__gt=0), name="blaapicall_numbers_positive"),
        ]
        indexes = [
            # append-only time series: BRIN is tiny and perfect for "last N days"
            BrinIndex(fields=["created_at"], name="blaapicall_created_brin"),
            models.Index(fields=["branch", "created_at"], name="blaapicall_branch_created_idx"),
        ]


# ----------------------------------------------------------------------- big tables (SQL)
class BlaFlaggedNumber(models.Model):
    phone = models.BigIntegerField(primary_key=True)
    reason_id = models.SmallIntegerField(null=True)
    country_id = models.SmallIntegerField(null=True)
    is_wireless = models.BooleanField(default=False)
    checked_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "bla_flaggednumber"


class BlaCleanNumber(models.Model):
    pk = models.CompositePrimaryKey("phone", "checked_on")
    phone = models.BigIntegerField()
    checked_on = models.DateField()
    reason_id = models.SmallIntegerField(null=True)
    country_id = models.SmallIntegerField(null=True)
    is_wireless = models.BooleanField(default=False)
    checked_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "bla_cleannumber"


class BlaDataBank(models.Model):
    phone = models.BigIntegerField(primary_key=True)
    status = models.SmallIntegerField(choices=BankStatus.choices)
    reason_id = models.SmallIntegerField(null=True)
    country_id = models.SmallIntegerField(null=True)
    first_checked_at = models.DateTimeField()
    last_checked_at = models.DateTimeField()
    times_checked = models.IntegerField(default=1)

    class Meta:
        managed = False
        db_table = "bla_databank"


class BlaBranchNumber(models.Model):
    pk = models.CompositePrimaryKey("branch_id", "phone")
    branch_id = models.UUIDField()
    phone = models.BigIntegerField()
    status = models.SmallIntegerField(choices=BankStatus.choices)
    first_checked_at = models.DateTimeField()
    last_checked_at = models.DateTimeField()
    last_checked_by_id = models.UUIDField(null=True)

    class Meta:
        managed = False
        db_table = "bla_branchnumber"


class BlaBankCounter(models.Model):
    pk = models.CompositePrimaryKey("scope_id", "area_code", "status")
    scope_id = models.UUIDField()
    area_code = models.SmallIntegerField()
    status = models.SmallIntegerField(choices=BankStatus.choices)
    total = models.BigIntegerField(default=0)

    class Meta:
        managed = False
        db_table = "bla_bankcounter"


# ----------------------------------------------------------------------- background exports
class ExportState(models.TextChoices):
    PENDING = "pending", "Waiting"
    RUNNING = "running", "Preparing"
    COMPLETED = "completed", "Ready"
    FAILED = "failed", "Failed"
    EXPIRED = "expired", "Removed"


EXPORT_ACTIVE = (ExportState.PENDING, ExportState.RUNNING)
MAX_EXPORT_AREA_CODES = 1000


def export_upload_path(instance, filename):
    from django.utils import timezone

    return f"bla_exports/{timezone.now():%Y/%m/%d}/{uuid.uuid4().hex}.csv"


class BlaExport(models.Model):
    """A Data Bank CSV built in the background (plan 03, section 9): the file is written by a
    Celery worker, then downloaded with a one-time link. Removed after SCRUB_FILE_KEEP_DAYS."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="+")
    # NULL = the whole company (Company Admin only)
    branch = models.ForeignKey("branches.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    status_filter = models.SmallIntegerField(choices=BankStatus.choices, null=True, blank=True)
    area_codes = ArrayField(models.SmallIntegerField(), default=list, blank=True)
    state = models.CharField(max_length=10, choices=ExportState.choices, default=ExportState.PENDING)
    total_rows = models.PositiveBigIntegerField(default=0)  # expected, from the counters
    written_rows = models.PositiveBigIntegerField(default=0)
    file = models.FileField(storage=private_storage, upload_to=export_upload_path, max_length=255, blank=True)
    size_bytes = models.PositiveBigIntegerField(default=0)
    error_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(state__in=ExportState.values), name="blaexport_state_valid"),
            models.CheckConstraint(
                condition=Q(status_filter__isnull=True) | Q(status_filter__in=BankStatus.values),
                name="blaexport_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(area_codes__len__lte=MAX_EXPORT_AREA_CODES), name="blaexport_area_codes_max"
            ),
            models.CheckConstraint(
                condition=~Q(state=ExportState.COMPLETED) | ~Q(file=""), name="blaexport_completed_has_file"
            ),
        ]
        indexes = [
            models.Index(fields=["created_by", "-created_at"], name="blaexport_user_created_idx"),
            models.Index(
                fields=["state", "heartbeat_at"], name="blaexport_active_idx",
                condition=Q(state__in=[s.value for s in EXPORT_ACTIVE]),
            ),
            models.Index(
                fields=["finished_at"], name="blaexport_completed_idx", condition=Q(state=ExportState.COMPLETED),
            ),
        ]

    def __str__(self):
        return f"Data Bank export {self.pk} ({self.state})"

    @property
    def is_active(self):
        return self.state in EXPORT_ACTIVE
