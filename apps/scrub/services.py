"""
Scrub engine business logic. Views stay thin: every rule lives here.

Branch rule (plan 01): a job belongs to ONE branch.
  * Branch Head / Employee -> always their own branch.
  * Company Admin (no branch) -> must say which branch the work is for.
"""
import datetime as dt
import logging

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.audit import services as audit
from apps.audit.models import AuditAction
from apps.branches.models import Branch
from apps.rbac import services as rbac
from apps.rbac.exceptions import PermissionMissing

from . import downloads, pipeline, registry
from .exceptions import (
    CheckerUnavailable, FeatureNotAvailable, InvalidPhone, JobNotCancellable, ResultsExpired,
    ResultsNotReady,
)
from .models import FinalStatus, JobStatus, JobType, ScrubFile, ScrubJob
from .phone import clean_phone
from .readers import inspect_upload

log = logging.getLogger(__name__)


# ======================================================================= shared checks
def user_feature_codes(user) -> list[str]:
    """Feature codes ("bla", ...) the user may run (built features only)."""
    perms = rbac.effective_permissions(user)
    return [f.code for f in registry.FEATURES.values() if f.available and f.permission in perms]


def check_features(user, codes) -> list[registry.FeatureDef]:
    codes = list(dict.fromkeys(codes or []))  # unique, keep order
    if not codes:
        raise ValidationError({"features": ["Tick at least one check."]})
    unknown = [c for c in codes if c not in registry.FEATURES]
    if unknown:
        raise ValidationError({"features": [f"Unknown check: {c}" for c in unknown]})
    rbac.require_features(user, [registry.FEATURES[c].permission for c in codes])
    not_built = [c for c in codes if not registry.FEATURES[c].available]
    if not_built:
        raise FeatureNotAvailable(not_built)
    return [registry.FEATURES[c] for c in codes]


def resolve_branch(user, branch_id) -> Branch:
    if user.can_access_all_branches:
        if not branch_id:
            raise ValidationError({"branch": ["Choose the branch this work is for."]})
        branch = Branch.objects.filter(pk=branch_id).first()
        if branch is None:
            raise ValidationError({"branch": ["Unknown branch."]})
    else:
        branch = user.branch
    if not branch.is_active:
        raise ValidationError({"branch": ["This branch is switched off."]})
    return branch


# ======================================================================= who sees which jobs
BRANCH_JOBS = "scrub.jobs.view"


def visible_jobs(user, queryset=None):
    """THE rule for job history (used by list, detail, cancel, download links, downloads):

      * own jobs            -> anyone who can scrub (any scrub feature)
      * all branch jobs     -> `scrub.jobs.view` (Company Admin: every branch)
      * neither             -> 403
    """
    queryset = ScrubJob.objects.all() if queryset is None else queryset
    queryset = queryset.for_user(user)  # branch isolation first, always
    if rbac.has_permissions(user, [BRANCH_JOBS]):
        return queryset
    if user_feature_codes(user):
        return queryset.filter(created_by=user)
    raise PermissionMissing({BRANCH_JOBS})


def visible_files(user):
    """Uploaded files follow the same rule: own uploads, or the branch's with `scrub.jobs.view`."""
    queryset = ScrubFile.objects.for_user(user)
    if rbac.has_permissions(user, [BRANCH_JOBS]):
        return queryset
    return queryset.filter(uploaded_by=user)


def results_available(job: ScrubJob) -> bool:
    keep_from = timezone.localdate() - dt.timedelta(days=settings.SCRUB_FILE_KEEP_DAYS)
    return job.created_on >= keep_from


# ======================================================================= upload
def upload_file(*, actor, uploaded, branch_id=None) -> ScrubFile:
    if not user_feature_codes(actor):
        raise PermissionDenied("You do not have any scrub feature.")
    branch = resolve_branch(actor, branch_id)
    info = inspect_upload(uploaded)
    return ScrubFile.objects.create(
        branch=branch,
        uploaded_by=actor,
        original_name=(uploaded.name or "upload")[-255:],
        file=uploaded,
        file_type=info.file_type,
        size_bytes=uploaded.size,
        sha256=info.sha256,
        has_header=info.has_header,
        columns=info.columns,
        preview=info.preview,
    )


# ======================================================================= file job
def start_file_job(*, actor, file: ScrubFile, phone_column, features, request=None) -> ScrubJob:
    feats = check_features(actor, features)
    if file.deleted_at is not None:
        raise ValidationError({"file": ["This file was removed after the keep period. Upload it again."]})
    if phone_column is None or not 0 <= int(phone_column) < len(file.columns):
        raise ValidationError({"phone_column": ["Choose the column with the phone numbers."]})
    if not file.branch.is_active:
        raise ValidationError({"branch": ["This branch is switched off."]})

    today = timezone.localdate()
    pipeline.ensure_partitions(today)
    job = ScrubJob.objects.create(
        branch_id=file.branch_id,
        created_by=actor,
        type=JobType.FILE,
        file=file,
        phone_column=int(phone_column),
        features=[f.code for f in feats],
        created_on=today,
    )
    audit.record(
        actor=actor, action=AuditAction.SCRUB_JOB_STARTED, target=job, branch_id=job.branch_id,
        request=request,
        changes={"file": file.original_name, "features": job.features, "column": file.columns[job.phone_column]},
    )
    transaction.on_commit(lambda: _enqueue(job.pk))
    return job


def _enqueue(job_id) -> None:
    """Hand the job to the workers. If the queue (Redis) is down, the job fails with a clear
    message right away instead of the request crashing or the job waiting forever."""
    from .tasks import clean_job  # local import: tasks import this module's siblings

    try:
        clean_job.delay(str(job_id))
    except Exception:
        log.exception("could not queue job=%s", job_id)
        pipeline._fail(job_id, "The background service is not reachable. Please try again in a few minutes.")


# ======================================================================= single number
def run_single(*, actor, raw_phone, features, branch_id=None, contact_name="") -> dict:
    """Check one number now. Must run WITHOUT an open transaction (it may call a paid API)."""
    feats = check_features(actor, features)
    branch = resolve_branch(actor, branch_id)
    cleaned = clean_phone(raw_phone)
    if cleaned.phone is None:
        reason = "empty" if cleaned.empty else cleaned.reason.label
        raise InvalidPhone(reason)
    phone = cleaned.phone
    contact_name = " ".join(str(contact_name or "").split())[:150]  # trimmed, single spaces

    today = timezone.localdate()
    now = timezone.now()
    pipeline.ensure_partitions(today)
    with transaction.atomic():
        job = ScrubJob.objects.create(
            branch=branch, created_by=actor, type=JobType.SINGLE, features=[f.code for f in feats],
            status=JobStatus.PROCESSING, created_on=today, started_at=now, heartbeat_at=now,
            total_rows=1, valid_count=1, contact_name=contact_name,
        )
        with connection.cursor() as cur:
            cur.execute(
                f"INSERT INTO {pipeline.JOB_NUMBER_TABLE} (created_on, job_id, phone, row_number) "
                "VALUES (%s, %s, %s, 1)",
                [today, job.pk, phone],
            )

    ctx = registry.CheckContext(
        job_id=str(job.pk), branch_id=str(branch.pk), user_id=str(actor.pk), contact_name=contact_name
    )
    try:
        outcomes = {f.code: registry.checker_for(f.code).check([phone], ctx) for f in feats}
        pipeline._with_retry(lambda: pipeline._save_batch(job, feats, [phone], outcomes))
    except Exception:
        log.exception("single check failed job=%s", job.pk)
        pipeline._fail(job.pk, "The check failed.")
        raise CheckerUnavailable() from None
    pipeline.finish_job(job.pk)
    job.refresh_from_db()
    result = describe_numbers(job, [phone], user=actor)[phone]
    if result["final_status"] == FinalStatus.ERROR.label:
        raise CheckerUnavailable()
    return {"job": job, "result": result}


def describe_numbers(job: ScrubJob, phones: list[int], *, user) -> dict[int, dict]:
    """Readable results of some numbers of a job (used by single search)."""
    feats = [registry.FEATURES[c] for c in job.features]
    show_cost = rbac.has_permissions(user, ["bla.usage.view"])
    cols = ["phone", "final_status"]
    for f in feats:
        cols += [f.status_column, *f.detail_columns]
        if f.from_cache_column:
            cols.append(f.from_cache_column)
    with connection.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(cols)} FROM {pipeline.JOB_NUMBER_TABLE} "
            "WHERE created_on = %s AND job_id = %s AND phone = ANY(%s)",
            [job.created_on, job.pk, phones],
        )
        rows = cur.fetchall()
    out = {}
    for row in rows:
        values = dict(zip(cols, row))
        checks = {}
        for f in feats:
            checker = registry.checker_for(f.code)
            info = {"status": downloads.status_label(values[f.status_column])}
            info.update(checker.describe(tuple(values[c] for c in f.detail_columns)))
            if f.from_cache_column and show_cost:
                info["from_database"] = values[f.from_cache_column]
            checks[f.code] = info
        out[values["phone"]] = {
            "phone": f"{values['phone']:010d}",
            "contact_name": job.contact_name,
            "final_status": FinalStatus(values["final_status"]).label,
            "checks": checks,
        }
    return out


# ======================================================================= cancel
def can_cancel(actor, job: ScrubJob) -> bool:
    if actor.can_access_all_branches or job.created_by_id == actor.pk:
        return True
    return actor.is_branch_head and actor.branch_id == job.branch_id


@transaction.atomic
def cancel_job(*, actor, job: ScrubJob, request=None) -> ScrubJob:
    if not can_cancel(actor, job):
        raise PermissionDenied("Only the person who started the job, the Branch Head or the Company Admin can cancel it.")
    job = ScrubJob.objects.select_for_update().get(pk=job.pk)
    if not job.is_running:
        raise JobNotCancellable()
    job.status = JobStatus.CANCELLED
    job.finished_at = timezone.now()
    job.shards_pending = 0
    job.save(update_fields=["status", "finished_at", "shards_pending", "updated_at"])
    audit.record(
        actor=actor, action=AuditAction.SCRUB_JOB_CANCELLED, target=job, branch_id=job.branch_id,
        request=request, changes={"processed": job.processed_count, "valid": job.valid_count},
    )
    return job


# ======================================================================= downloads
DOWNLOADABLE = (JobStatus.COMPLETED, JobStatus.CANCELLED)


def create_job_download_link(*, actor, job: ScrubJob, file_type: str, request=None) -> dict:
    if file_type not in downloads.JOB_FILE_TYPES:
        raise ValidationError({"type": [f"Choose one of: {', '.join(downloads.JOB_FILE_TYPES)}."]})
    if job.status not in DOWNLOADABLE:
        raise ResultsNotReady()
    if not results_available(job):
        raise ResultsExpired()
    audit.record(
        actor=actor, action=AuditAction.SCRUB_RESULT_DOWNLOADED, target=job, branch_id=job.branch_id,
        request=request, changes={"type": file_type},
    )
    return downloads.create_link(user=actor, kind="job", params={"job_id": str(job.pk), "type": file_type})


def job_download(user, params):
    """Runs when the one-time link is opened: access is checked again, right now."""
    rbac.require_permissions(user, ["scrub.jobs.download"])
    job = visible_jobs(user).filter(pk=params["job_id"]).first()
    if job is None:
        raise NotFound()
    if not results_available(job):
        raise ResultsExpired()
    return downloads.job_file(job, params["type"])
