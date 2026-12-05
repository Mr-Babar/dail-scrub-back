"""
Common scrub engine tables (plan 03, section 5.1).

Small tables (normal Django models):   ScrubFile, ScrubJob
Big tables (partitioned by day, made by SQL in migration 0002, `managed = False`):
    ScrubJobNumber   - every clean number of a job + its results   (kept SCRUB_FILE_KEEP_DAYS)
    ScrubRejectedRow - rows removed while cleaning                  (kept SCRUB_FILE_KEEP_DAYS)
"""
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import F, Q

from apps.common.models import BranchScopedModel

from .phone import RejectReason  # noqa: F401  (re-exported for callers)
from .storage import private_storage, upload_path


class CheckStatus(models.IntegerChoices):
    """Result of ONE feature for ONE number (smallint in the big tables)."""

    NOT_RUN = 0, "not_run"
    CLEAN = 1, "clean"
    FLAGGED = 2, "flagged"
    ERROR = 3, "error"


class FinalStatus(models.IntegerChoices):
    PENDING = 0, "pending"
    CLEAN = 1, "clean"
    FLAGGED = 2, "flagged"
    ERROR = 3, "error"


class FileType(models.TextChoices):
    CSV = "csv", "CSV"
    XLSX = "xlsx", "Excel (.xlsx)"


class JobType(models.TextChoices):
    SINGLE = "single", "Single number"
    FILE = "file", "File"


class JobStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CLEANING = "cleaning", "Cleaning"
    PROCESSING = "processing", "Processing"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"


RUNNING_STATUSES = (JobStatus.PENDING, JobStatus.CLEANING, JobStatus.PROCESSING)
FEATURE_CODES = ("bla", "tcpa", "tcpa_blacklist", "suppression", "voip")


class ScrubFile(BranchScopedModel):
    uploaded_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="+")
    original_name = models.CharField(max_length=255)
    file = models.FileField(storage=private_storage, upload_to=upload_path, max_length=255)
    file_type = models.CharField(max_length=4, choices=FileType.choices)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    has_header = models.BooleanField(default=True)
    columns = models.JSONField(default=list)
    preview = models.JSONField(default=list)
    deleted_at = models.DateTimeField(null=True, blank=True)  # file removed by cleanup

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(file_type__in=FileType.values), name="scrubfile_type_valid"),
            models.CheckConstraint(condition=Q(size_bytes__gt=0), name="scrubfile_size_positive"),
            models.CheckConstraint(condition=~Q(original_name=""), name="scrubfile_name_not_blank"),
        ]
        indexes = [
            models.Index(fields=["branch", "-created_at"], name="scrubfile_branch_created_idx"),
            # cleanup: files still on disk, oldest first
            models.Index(
                fields=["created_at"], name="scrubfile_live_created_idx", condition=Q(deleted_at__isnull=True)
            ),
        ]

    def __str__(self):
        return self.original_name


class ScrubJob(BranchScopedModel):
    created_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="+")
    type = models.CharField(max_length=6, choices=JobType.choices)
    file = models.ForeignKey(ScrubFile, on_delete=models.PROTECT, null=True, blank=True, related_name="jobs")
    phone_column = models.PositiveSmallIntegerField(null=True, blank=True)
    features = ArrayField(models.CharField(max_length=20), size=len(FEATURE_CODES))
    status = models.CharField(max_length=10, choices=JobStatus.choices, default=JobStatus.PENDING)
    # Partition key of this job's rows in the big tables (= job day).
    created_on = models.DateField()
    # Single search only: the name typed with the number ("search by name and number").
    contact_name = models.CharField(max_length=150, blank=True, default="")

    total_rows = models.PositiveBigIntegerField(default=0)
    empty_count = models.PositiveBigIntegerField(default=0)
    invalid_count = models.PositiveBigIntegerField(default=0)
    duplicate_count = models.PositiveBigIntegerField(default=0)
    valid_count = models.PositiveBigIntegerField(default=0)
    processed_count = models.PositiveBigIntegerField(default=0)
    clean_count = models.PositiveBigIntegerField(default=0)
    flagged_count = models.PositiveBigIntegerField(default=0)
    error_count = models.PositiveBigIntegerField(default=0)
    from_cache_count = models.PositiveBigIntegerField(default=0)  # free (database)
    from_api_count = models.PositiveBigIntegerField(default=0)  # paid (API)

    shards_pending = models.PositiveSmallIntegerField(default=0)
    error_message = models.CharField(max_length=500, blank=True, default="")
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(type__in=JobType.values), name="scrubjob_type_valid"),
            models.CheckConstraint(condition=Q(status__in=JobStatus.values), name="scrubjob_status_valid"),
            models.CheckConstraint(
                condition=(
                    Q(type=JobType.FILE, file__isnull=False, phone_column__isnull=False)
                    | Q(type=JobType.SINGLE, file__isnull=True, phone_column__isnull=True)
                ),
                name="scrubjob_file_matches_type",
            ),
            models.CheckConstraint(
                condition=Q(features__len__gte=1) & Q(features__contained_by=list(FEATURE_CODES)),
                name="scrubjob_features_valid",
            ),
            models.CheckConstraint(
                condition=Q(processed_count__lte=F("valid_count")), name="scrubjob_processed_lte_valid"
            ),
        ]
        indexes = [
            models.Index(fields=["branch", "-created_at"], name="scrubjob_branch_created_idx"),
            models.Index(fields=["branch", "status"], name="scrubjob_branch_status_idx"),
            models.Index(fields=["created_by", "-created_at"], name="scrubjob_user_created_idx"),
            # stuck-job check only looks at running jobs
            models.Index(
                fields=["status", "heartbeat_at"],
                name="scrubjob_running_idx",
                condition=Q(status__in=[s.value for s in RUNNING_STATUSES]),
            ),
        ]

    def __str__(self):
        return f"{self.type} job {self.pk} ({self.status})"

    @property
    def is_running(self):
        return self.status in RUNNING_STATUSES


class ScrubJobNumber(models.Model):
    """Partitioned by day (`created_on`). Read-only model: written with SQL / COPY."""

    pk = models.CompositePrimaryKey("created_on", "job_id", "phone")
    created_on = models.DateField()
    job_id = models.UUIDField()
    phone = models.BigIntegerField()
    row_number = models.IntegerField()
    bla_status = models.SmallIntegerField(choices=CheckStatus.choices, default=CheckStatus.NOT_RUN)
    bla_reason_id = models.SmallIntegerField(null=True)
    bla_country_id = models.SmallIntegerField(null=True)
    bla_from_cache = models.BooleanField(null=True)
    suppression_status = models.SmallIntegerField(choices=CheckStatus.choices, default=CheckStatus.NOT_RUN)
    voip_status = models.SmallIntegerField(choices=CheckStatus.choices, default=CheckStatus.NOT_RUN)
    # TCPA (plan 04) - columns added by apps/tcpa migration 0003
    tcpa_status = models.SmallIntegerField(choices=CheckStatus.choices, default=CheckStatus.NOT_RUN)
    tcpa_reason_id = models.SmallIntegerField(null=True)
    tcpa_from_cache = models.BooleanField(null=True)
    tcpab_status = models.SmallIntegerField(choices=CheckStatus.choices, default=CheckStatus.NOT_RUN)
    final_status = models.SmallIntegerField(choices=FinalStatus.choices, default=FinalStatus.PENDING)

    class Meta:
        managed = False
        db_table = "scrub_jobnumber"


class ScrubRejectedRow(models.Model):
    pk = models.CompositePrimaryKey("created_on", "job_id", "row_number")
    created_on = models.DateField()
    job_id = models.UUIDField()
    row_number = models.IntegerField()
    raw_value = models.CharField(max_length=64)
    reason = models.SmallIntegerField(choices=RejectReason.choices)

    class Meta:
        managed = False
        db_table = "scrub_rejectedrow"
