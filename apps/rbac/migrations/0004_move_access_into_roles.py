"""
Step 3 of section 11: move today's access into roles WITHOUT changing anyone's access.

  * per-position bundles  -> system roles "Branch Head — Standard" / "Employee — Standard",
                             given to every user of that position
  * `permissions.assign`  -> `roles.assign` + `roles.view` (same power in the new model)
  * direct feature grants -> roles named after the features, shared by users with the same set:
        Branch Heads: a company role for Branch Heads
        Employees:    a branch role in the employee's branch

Codes are hard-coded on purpose: a migration must not depend on today's catalog file.
"""
from collections import defaultdict

from django.db import migrations

STANDARD_NAMES = {"branch_head": "Branch Head — Standard", "employee": "Employee — Standard"}
STANDARD_DESCRIPTIONS = {
    "branch_head": "Standard access for Branch Heads. Created automatically.",
    "employee": "Standard access for Employees. Created automatically.",
}
FEATURE_NAMES = {"scrub.bla": "BLA", "scrub.suppression": "Suppression", "scrub.voip": "VoIP"}
NEW_CODES = {
    "roles.view": ("View roles", 4),
    "roles.assign": ("Give roles", 6),
}


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    RolePermission = apps.get_model("rbac", "RolePermission")
    UserRole = apps.get_model("rbac", "UserRole")
    Legacy = apps.get_model("rbac", "LegacyPositionPermission")
    UserPermission = apps.get_model("rbac", "UserPermission")
    User = apps.get_model("accounts", "User")

    # Only needed when there is real data to move. On a brand-new database the catalog sync
    # (after migrate) creates these codes itself and puts them into the standard roles.
    if Legacy.objects.filter(permission__code="permissions.assign").exists():
        for code, (name, order) in NEW_CODES.items():
            Permission.objects.get_or_create(
                code=code, defaults={"name": name, "category": "access", "sort_order": order}
            )
    perms = {p.code: p for p in Permission.objects.filter(is_active=True)}

    def grant(role, codes):
        RolePermission.objects.bulk_create(
            [RolePermission(role=role, permission=perms[c]) for c in sorted(codes) if c in perms]
        )

    # 1. standard roles = today's per-position bundles
    for position, name in STANDARD_NAMES.items():
        codes = set(
            Legacy.objects.filter(role=position).values_list("permission__code", flat=True)
        )
        if "permissions.assign" in codes:
            codes = (codes - {"permissions.assign"}) | {"roles.assign", "roles.view"}
        role = Role.objects.create(
            name=name, description=STANDARD_DESCRIPTIONS[position], position=position, is_system=True
        )
        grant(role, codes)
        UserRole.objects.bulk_create(
            [UserRole(user=u, role=role) for u in User.objects.filter(position=position)]
        )

    # 2. direct feature grants -> shared feature roles
    groups = defaultdict(list)
    for user in User.objects.filter(direct_permissions__isnull=False).distinct():
        codes = tuple(
            sorted(UserPermission.objects.filter(user=user).values_list("permission__code", flat=True))
        )
        if user.position == "branch_head":
            groups[("branch_head", None, codes)].append(user)
        elif user.position == "employee":
            groups[("employee", user.branch_id, codes)].append(user)
        # Company Admins already have everything; nothing to move.

    for (position, branch_id, codes), users in groups.items():
        label = ", ".join(FEATURE_NAMES.get(c, c) for c in codes)
        prefix = "Branch Head features" if position == "branch_head" else "Features"
        role = Role.objects.create(
            name=f"{prefix}: {label}",
            description="Moved automatically from features given person by person.",
            position=position,
            branch_id=branch_id,
        )
        grant(role, codes)
        UserRole.objects.bulk_create([UserRole(user=u, role=role) for u in users])


class Migration(migrations.Migration):
    dependencies = [("rbac", "0003_custom_roles")]

    # Irreversible on purpose: going back would need the old per-person model.
    operations = [migrations.RunPython(forwards)]
