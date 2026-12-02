"""Copy the code catalog into the database. Safe to run any number of times (runs after migrate)."""
import logging

from django.db import transaction

from apps.accounts.models import Position

from .catalog import BY_CODE, CATALOG, ROLE_POSITIONS, allowed_codes
from .models import Permission, Role, RolePermission

log = logging.getLogger(__name__)

STANDARD_ROLES = {
    Position.BRANCH_HEAD: ("Branch Head — Standard", "Standard access for Branch Heads. Created automatically."),
    Position.EMPLOYEE: ("Employee — Standard", "Standard access for Employees. Created automatically."),
}


@transaction.atomic
def sync_catalog() -> dict:
    existing = {p.code: p for p in Permission.objects.select_for_update()}
    created, updated = [], []

    for order, d in enumerate(CATALOG):
        fields = {
            "name": d.name,
            "description": d.description,
            "category": d.category,
            "is_feature": d.is_feature,
            "is_active": True,
            "sort_order": order,
        }
        perm = existing.get(d.code)
        if perm is None:
            existing[d.code] = Permission.objects.create(code=d.code, **fields)
            created.append(d.code)
        elif any(getattr(perm, k) != v for k, v in fields.items()):
            Permission.objects.filter(pk=perm.pk).update(**fields)
            updated.append(d.code)

    # Codes no longer in the catalog: switch off, never delete (audit history stays readable).
    deactivated = list(
        Permission.objects.exclude(code__in=BY_CODE).filter(is_active=True).values_list("code", flat=True)
    )
    Permission.objects.filter(code__in=deactivated).update(is_active=False)

    # Standard (system) roles always exist, one per position.
    standard = {}
    for position in ROLE_POSITIONS:
        name, description = STANDARD_ROLES[position]
        standard[position], _ = Role.objects.get_or_create(
            is_system=True, position=position, defaults={"name": name, "description": description}
        )

    # NEW codes go into the standard role of their default positions. Existing codes are never
    # re-added, so the Company Admin's edits to the standard roles are respected.
    RolePermission.objects.bulk_create(
        [
            RolePermission(role=standard[position], permission=existing[code])
            for code in created
            for position in BY_CODE[code].default_positions
        ],
        ignore_conflicts=True,
    )

    # Safety net: if the catalog was tightened, remove permissions a position may no longer hold.
    for position in ROLE_POSITIONS:
        RolePermission.objects.filter(role__position=position).exclude(
            permission__code__in=allowed_codes(position)
        ).delete()

    if created or updated or deactivated:
        log.info("rbac catalog synced created=%s updated=%s deactivated=%s", created, updated, deactivated)
    return {"created": created, "updated": updated, "deactivated": deactivated}
