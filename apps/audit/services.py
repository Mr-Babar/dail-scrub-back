"""
The ONLY way to write audit rows. Call it inside the same transaction as the
change itself, so a change and its audit row are saved together or not at all.
"""
from apps.common.request import client_ip, user_agent

from .models import AuditLog


def record(*, actor, action, target, changes=None, branch_id=None, request=None) -> AuditLog:
    return AuditLog.objects.create(
        actor=actor,
        actor_email=getattr(actor, "email", "") or "",
        action=action,
        target_type=target._meta.label_lower,
        target_id=str(target.pk),
        target_repr=str(target)[:255],
        branch_id=branch_id,
        changes=changes or {},
        ip=client_ip(request)[:45],
        user_agent=user_agent(request),
    )


def diff(instance, new_values: dict) -> dict:
    """{"field": {"from": old, "to": new}} for every field that really changes."""
    out = {}
    for field, new in new_values.items():
        old = getattr(instance, field)
        old_cmp = getattr(old, "pk", old)
        new_cmp = getattr(new, "pk", new)
        if old_cmp != new_cmp:
            out[field] = {"from": _plain(old), "to": _plain(new)}
    return out


def _plain(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "pk"):
        return str(value)  # e.g. branch name
    return str(value)
