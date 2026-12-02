from django.db import transaction

from apps.audit import services as audit
from apps.audit.models import AuditAction

from .models import Branch


@transaction.atomic
def create_branch(*, actor, validated_data: dict, request=None) -> Branch:
    branch = Branch.objects.create(**validated_data)
    audit.record(
        actor=actor,
        action=AuditAction.BRANCH_CREATED,
        target=branch,
        changes={k: v for k, v in validated_data.items() if v not in ("", None)},
        branch_id=branch.pk,
        request=request,
    )
    return branch


@transaction.atomic
def update_branch(*, actor, branch: Branch, validated_data: dict, request=None) -> Branch:
    changes = audit.diff(branch, validated_data)
    if not changes:
        return branch
    for field, value in validated_data.items():
        setattr(branch, field, value)
    branch.save(update_fields=[*validated_data.keys(), "updated_at"])
    audit.record(
        actor=actor,
        action=AuditAction.BRANCH_UPDATED,
        target=branch,
        changes=changes,
        branch_id=branch.pk,
        request=request,
    )
    return branch
