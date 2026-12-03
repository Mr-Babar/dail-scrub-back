"""
Append-only audit trail of business changes (who changed what, when, from where).

Rows are NEVER updated or deleted: the API and admin offer no way to do it, and a
PostgreSQL trigger (see migration 0002) rejects UPDATE / DELETE at database level.
"""
import uuid

from django.db import models


class AuditAction(models.TextChoices):
    USER_CREATED = "user.created", "User created"
    USER_UPDATED = "user.updated", "User updated"
    USER_ACTIVATED = "user.activated", "User activated"
    USER_DEACTIVATED = "user.deactivated", "User deactivated"
    USER_PASSWORD_CHANGED = "user.password_changed", "Password changed"
    BRANCH_CREATED = "branch.created", "Branch created"
    BRANCH_UPDATED = "branch.updated", "Branch updated"
    ROLE_CREATED = "role.created", "Role created"
    ROLE_UPDATED = "role.updated", "Role updated"
    ROLE_DELETED = "role.deleted", "Role deleted"
    ROLE_ASSIGNED = "role.assigned", "Role given"
    ROLE_UNASSIGNED = "role.unassigned", "Role taken away"
    ROLE_PERMISSION_AUTO_REMOVED = "role.permission_auto_removed", "Permission removed automatically"
    SCRUB_JOB_STARTED = "scrub.job_started", "Scrub job started"
    SCRUB_JOB_CANCELLED = "scrub.job_cancelled", "Scrub job cancelled"
    SCRUB_RESULT_DOWNLOADED = "scrub.result_downloaded", "Scrub result downloaded"
    BLA_BANK_EXPORTED = "bla.bank_exported", "Data Bank exported"
    COMPANY_SETTINGS_UPDATED = "company.settings_updated", "Company settings changed"
    # Section 10 actions: no longer written, kept so old history rows stay valid and readable.
    PERMISSION_GRANTED = "permission.granted", "Feature given"
    PERMISSION_REVOKED = "permission.revoked", "Feature taken away"
    ROLE_PERMISSION_GRANTED = "role_permission.granted", "Role permission added"
    ROLE_PERMISSION_REVOKED = "role_permission.revoked", "Role permission removed"


class AuditLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # PROTECT: history must never lose its actor. Users are deactivated, not deleted.
    actor = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    actor_email = models.EmailField(max_length=254, blank=True, default="")  # snapshot
    action = models.CharField(max_length=40, choices=AuditAction.choices)
    target_type = models.CharField(max_length=60)
    target_id = models.CharField(max_length=64)
    target_repr = models.CharField(max_length=255, blank=True, default="")  # snapshot
    # The branch the change belongs to (for branch-scoped audit views). NULL = company level.
    branch = models.ForeignKey(
        "branches.Branch", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    changes = models.JSONField(default=dict, blank=True)
    ip = models.CharField(max_length=45, blank=True, default="")
    user_agent = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action__in=AuditAction.values), name="auditlog_action_valid"
            ),
        ]
        indexes = [
            models.Index(fields=["-created_at"], name="audit_created_idx"),
            models.Index(fields=["branch", "-created_at"], name="audit_branch_created_idx"),
            models.Index(fields=["target_type", "target_id"], name="audit_target_idx"),
            models.Index(fields=["actor", "-created_at"], name="audit_actor_created_idx"),
            models.Index(fields=["action", "-created_at"], name="audit_action_created_idx"),
        ]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.target_repr}"
