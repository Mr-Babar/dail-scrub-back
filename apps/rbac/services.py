"""
RBAC business logic (plan 01 section 11). Every "may this person do X?" is answered here.

  Effective permissions = union of the permissions of ALL the user's roles.
  Company Admin / Super User = every active permission, with no query at all.
  Results are remembered on the user object for ONE request only, so every change
  works on the very next request.

Three checks for role management, like everything else:
  1. permission  (roles.view / roles.manage / roles.assign)  - in the views
  2. scope       (Branch Head: company roles + own branch roles only)
  3. ceiling     (Branch Head can only use permissions he has himself)
"""
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Position, User
from apps.accounts.policies import can_manage
from apps.audit import services as audit
from apps.audit.models import AuditAction

from .catalog import ALL_CODES, BY_CODE, allowed_codes
from .exceptions import FeatureNotPermitted, PermissionMissing, RoleInUse
from .models import Permission, Role, RolePermission, UserRole

_CACHE_ATTR = "_rbac_effective_permissions"


# ======================================================================= reading
def reset_cache(user) -> None:
    """Forget what we remembered about the user's roles/permissions (call after any change)."""
    if user is None:
        return
    if hasattr(user, _CACHE_ATTR):
        delattr(user, _CACHE_ATTR)
    # A list view may have prefetched the user's roles; that copy is stale now.
    getattr(user, "_prefetched_objects_cache", {}).pop("user_roles", None)


def effective_permissions(user) -> frozenset[str]:
    if user is None or not getattr(user, "is_authenticated", False):
        return frozenset()
    cached = getattr(user, _CACHE_ATTR, None)
    if cached is not None:
        return cached

    if user.can_access_all_branches:
        perms = ALL_CODES  # Company Admin / Super User: everything, zero queries
    else:
        perms = frozenset(
            Permission.objects.filter(is_active=True, grants__role__assignments__user=user)
            .values_list("code", flat=True)
            .distinct()
        )
    setattr(user, _CACHE_ATTR, perms)
    return perms


def missing_permissions(user, codes) -> set[str]:
    return set(codes) - effective_permissions(user)


def has_permissions(user, codes) -> bool:
    return not missing_permissions(user, codes)


def require_permissions(user, codes) -> None:
    missing = missing_permissions(user, codes)
    if missing:
        raise PermissionMissing(missing)


def require_features(user, codes) -> None:
    """For plan 02 scrub endpoints: 403 `feature_not_permitted` with the missing ones."""
    missing = missing_permissions(user, codes)
    if missing:
        raise FeatureNotPermitted(missing)


def prefetch_user_roles() -> Prefetch:
    """Use on user querysets so `role_summaries` needs no query per row."""
    return Prefetch("user_roles", queryset=UserRole.objects.select_related("role").order_by("role__name"))


def role_summaries(user) -> list[dict]:
    cache = getattr(user, "_prefetched_objects_cache", {})
    links = cache["user_roles"] if "user_roles" in cache else (
        user.user_roles.select_related("role").order_by("role__name")
    )
    return [{"id": str(link.role_id), "name": link.role.name} for link in links]


def roles_with_details(queryset=None):
    """Roles + branch + active permissions + user count in a fixed number of queries."""
    queryset = Role.objects.all() if queryset is None else queryset
    return (
        queryset.select_related("branch")
        .prefetch_related(
            Prefetch(
                "grants",
                queryset=RolePermission.objects.filter(permission__is_active=True)
                .select_related("permission")
                .order_by("permission__code"),
            )
        )
        .annotate(user_count=Count("assignments", distinct=True))
    )


def role_codes(role) -> list[str]:
    cache = getattr(role, "_prefetched_objects_cache", {})
    if "grants" in cache:
        return [g.permission.code for g in cache["grants"]]
    return sorted(
        role.grants.filter(permission__is_active=True).values_list("permission__code", flat=True)
    )


def _can_edit_scope(actor, role) -> bool:
    if actor.can_access_all_branches:
        return True
    # Branch Head: only branch roles of his own branch (never company / system roles).
    return role.branch_id is not None and role.branch_id == actor.branch_id


def role_abilities(actor, role) -> dict:
    perms = effective_permissions(actor)
    in_scope = _can_edit_scope(actor, role)  # Branch Head: only his own branch's roles
    edit = "roles.manage" in perms and in_scope
    return {
        "edit": edit,
        "delete": edit and not role.is_system,
        "assign": "roles.assign" in perms
        and (actor.can_access_all_branches or (in_scope and set(role_codes(role)) <= perms)),
    }


def user_roles_state(actor, target) -> dict:
    """What GET/PUT /users/{id}/roles/ returns (roles are Role objects, serialized by the view)."""
    held = list(roles_with_details(Role.objects.filter(assignments__user=target)))
    if target.can_access_all_branches:
        effective = sorted(ALL_CODES)
    else:
        effective = sorted({code for role in held for code in role_codes(role)})
    can_change = []
    if can_manage(actor, target):
        fitting = roles_with_details(Role.objects.for_user(actor).fitting(target))
        can_change = sorted(str(r.pk) for r in fitting if role_abilities(actor, r)["assign"])
    return {"user_id": str(target.pk), "roles": held, "effective": effective, "can_change": can_change}


# ======================================================================= validation helpers
def _check_codes(actor, position, codes, *, field="permissions", ceiling=None) -> set[str]:
    codes = set(codes)
    unknown = codes - ALL_CODES
    if unknown:
        raise ValidationError({field: [f"Unknown permission: {c}" for c in sorted(unknown)]})
    label = Position(position).label
    not_allowed = codes - allowed_codes(position)
    if not_allowed:
        raise ValidationError(
            {field: [f"{BY_CODE[c].name} is not allowed in roles for {label}s." for c in sorted(not_allowed)]}
        )
    if ceiling is not None:
        over = codes - ceiling
        if over:
            raise ValidationError(
                {field: [f"No active Branch Head of this branch has {BY_CODE[c].name}." for c in sorted(over)]}
            )
    return codes


def _require_held(actor, codes, detail):
    missing = missing_permissions(actor, codes)
    if missing:
        raise PermissionMissing(missing, detail=detail)


def _clean_name(name) -> str:
    name = (name or "").strip()
    if not name:
        raise ValidationError({"name": ["Name is required."]})
    return name


def _check_name_free(name, branch_id, exclude_pk=None):
    qs = Role.objects.filter(name__iexact=name, branch_id=branch_id) if branch_id else Role.objects.filter(
        name__iexact=name, branch__isnull=True
    )
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    if qs.exists():
        raise ValidationError({"name": ["A role with this name already exists here."]})


def branch_ceiling(branch_id):
    """Union of the permissions of the branch's ACTIVE Branch Heads. None = no active head."""
    heads = User.objects.filter(
        branch_id=branch_id, position=Position.BRANCH_HEAD, is_deactivated=False
    )
    if not heads.exists():
        return None
    return set(
        Permission.objects.filter(is_active=True, grants__role__assignments__user__in=heads)
        .values_list("code", flat=True)
        .distinct()
    )


# ======================================================================= roles
@transaction.atomic
def create_role(*, actor, data: dict, request=None) -> Role:
    name = _clean_name(data.get("name"))
    description = (data.get("description") or "").strip()
    codes = data.get("permissions", [])
    branch = data.get("branch")
    position = data.get("position") or Position.EMPLOYEE

    if actor.can_access_all_branches:
        if branch is not None and position != Position.EMPLOYEE:
            raise ValidationError({"position": ["Branch roles are always for Employees."]})
    else:
        # Branch Head: branch roles of his own branch, for his employees.
        if branch is not None and branch.pk != actor.branch_id:
            raise ValidationError({"branch": ["You can only create roles for your own branch."]})
        if position != Position.EMPLOYEE:
            raise ValidationError({"position": ["Branch roles are always for Employees."]})
        branch = actor.branch

    if position not in (Position.BRANCH_HEAD, Position.EMPLOYEE):
        raise ValidationError({"position": ["Roles are made for Branch Heads or Employees."]})
    if branch is not None and not branch.is_active:
        raise ValidationError({"branch": ["This branch is switched off."]})

    ceiling = branch_ceiling(branch.pk) if (branch is not None and actor.can_access_all_branches) else None
    codes = _check_codes(actor, position, codes, ceiling=ceiling)
    _require_held(actor, codes, "You can only put permissions you have into a role.")
    _check_name_free(name, branch.pk if branch else None)

    try:
        with transaction.atomic():
            role = Role.objects.create(
                name=name, description=description, position=position, branch=branch,
                created_by=actor, updated_by=actor,
            )
    except IntegrityError:  # two people creating the same name at the same moment
        raise ValidationError({"name": ["A role with this name already exists here."]})
    perms = Permission.objects.filter(code__in=codes, is_active=True)
    RolePermission.objects.bulk_create([RolePermission(role=role, permission=p) for p in perms])

    audit.record(
        actor=actor, action=AuditAction.ROLE_CREATED, target=role, branch_id=role.branch_id,
        request=request,
        changes={
            "name": role.name, "position": role.position,
            "branch": str(branch) if branch else None, "permissions": sorted(codes),
        },
    )
    return role


@transaction.atomic
def update_role(*, actor, role: Role, data: dict, request=None) -> Role:
    role = Role.objects.select_for_update().get(pk=role.pk)  # serialise concurrent edits
    if not _can_edit_scope(actor, role):
        raise PermissionMissing(set(), detail="You can only edit roles of your own branch.")

    changes = {}
    if "name" in data:
        name = _clean_name(data["name"])
        if name != role.name:
            _check_name_free(name, role.branch_id, exclude_pk=role.pk)
            changes["name"] = {"from": role.name, "to": name}
            role.name = name
    if "description" in data:
        description = (data["description"] or "").strip()
        if description != role.description:
            changes["description"] = {"from": role.description, "to": description}
            role.description = description

    removed = set()
    if "permissions" in data:
        current = set(role_codes(role))
        ceiling = None
        if role.branch_id and actor.can_access_all_branches:
            ceiling = branch_ceiling(role.branch_id)
        wanted = _check_codes(actor, role.position, data["permissions"])
        added, removed = wanted - current, current - wanted
        if ceiling is not None:
            _check_codes(actor, role.position, added, ceiling=ceiling)
        _require_held(
            actor, added | removed, "You can only add or remove permissions you have yourself."
        )
        if removed:
            RolePermission.objects.filter(role=role, permission__code__in=removed).delete()
        if added:
            perms = Permission.objects.filter(code__in=added, is_active=True)
            RolePermission.objects.bulk_create([RolePermission(role=role, permission=p) for p in perms])
        if added:
            changes["permissions_added"] = sorted(added)
        if removed:
            changes["permissions_removed"] = sorted(removed)

    if not changes:
        return role
    role.updated_by = actor
    try:
        with transaction.atomic():
            role.save()
    except IntegrityError:
        raise ValidationError({"name": ["A role with this name already exists here."]})
    audit.record(
        actor=actor, action=AuditAction.ROLE_UPDATED, target=role, branch_id=role.branch_id,
        changes=changes, request=request,
    )

    # Branch Heads holding this role may just have lost permissions -> rule 8.
    if removed and role.position == Position.BRANCH_HEAD:
        branches = (
            User.objects.filter(user_roles__role=role).values_list("branch_id", flat=True).distinct()
        )
        enforce_branch_ceiling(
            branch_ids=list(branches), actor=actor, request=request,
            reason=f'Removed from the Branch Head role "{role.name}".',
        )
    return role


@transaction.atomic
def delete_role(*, actor, role: Role, request=None) -> None:
    role = Role.objects.select_for_update().get(pk=role.pk)
    if not _can_edit_scope(actor, role):
        raise PermissionMissing(set(), detail="You can only delete roles of your own branch.")
    if role.is_system:
        raise ValidationError({"role": ["Standard roles cannot be deleted. You can edit them."]})
    user_count = role.assignments.count()
    if user_count:
        raise RoleInUse(user_count)
    audit.record(
        actor=actor, action=AuditAction.ROLE_DELETED, target=role, branch_id=role.branch_id,
        request=request,
        changes={
            "name": role.name, "position": role.position,
            "branch": str(role.branch) if role.branch_id else None,
            "permissions": role_codes(role),
        },
    )
    role.delete()


# ======================================================================= giving roles
def _fits(role, user) -> bool:
    return role.position == user.position and (role.branch_id is None or role.branch_id == user.branch_id)


@transaction.atomic
def set_user_roles(*, actor, target, role_ids, request=None) -> dict:
    """Replace the target's roles with `role_ids` (rules 6 + 7), auditing every difference."""
    if not can_manage(actor, target):
        raise PermissionMissing(set(), detail="You are not allowed to change this user's roles.")
    User.objects.select_for_update().filter(pk=target.pk).first()  # one change at a time per user

    wanted_ids = {str(i) for i in role_ids}
    current = {str(r.pk): r for r in roles_with_details(Role.objects.filter(assignments__user=target))}
    visible_qs = Role.objects.for_user(actor)
    # Roles the actor cannot see (e.g. company roles, for a Branch Head) are never touched:
    # they stay exactly as they are, whether or not the client sent them.
    held_visible = {str(pk) for pk in visible_qs.filter(pk__in=current).values_list("pk", flat=True)}
    hidden_held = set(current) - held_visible
    wanted_ids |= hidden_held

    visible = {
        str(r.pk): r
        for r in roles_with_details(visible_qs.filter(pk__in=wanted_ids - hidden_held))
    }
    unknown = wanted_ids - hidden_held - set(visible)
    if unknown:
        raise ValidationError({"roles": [f"Unknown role: {i}" for i in sorted(unknown)]})
    misfit = [r.name for r in visible.values() if not _fits(r, target)]
    if misfit:
        raise ValidationError({"roles": [f'"{n}" does not fit this user\'s position or branch.' for n in misfit]})
    visible.update({i: current[i] for i in hidden_held})
    to_add = [visible[i] for i in sorted(wanted_ids - set(current))]
    to_remove = [current[i] for i in sorted(set(current) - wanted_ids)]

    if not actor.can_access_all_branches:
        needed = {code for role in to_add + to_remove for code in role_codes(role)}
        _require_held(actor, needed, "You can only give or take roles whose permissions you all have.")

    if to_remove:
        UserRole.objects.filter(user=target, role__in=to_remove).delete()
    if to_add:
        UserRole.objects.bulk_create([UserRole(user=target, role=r, assigned_by=actor) for r in to_add])
    for role, action in [(r, AuditAction.ROLE_ASSIGNED) for r in to_add] + [
        (r, AuditAction.ROLE_UNASSIGNED) for r in to_remove
    ]:
        audit.record(
            actor=actor, action=action, target=target, branch_id=target.branch_id, request=request,
            changes={"role": role.name, "role_id": str(role.pk)},
        )

    reset_cache(target)
    if to_remove and target.position == Position.BRANCH_HEAD:
        enforce_branch_ceiling(
            branch_ids=[target.branch_id], actor=actor, request=request,
            reason=f"Branch Head {target.name} lost a role.",
        )
    return user_roles_state(actor, target)


def give_standard_role(*, actor, user, request=None):
    """The standard role of the user's position, if the actor may give it. Returns it or None."""
    role = roles_with_details(Role.objects.filter(is_system=True, position=user.position)).first()
    if role is None or not _fits(role, user):
        return None
    if actor is not None and not actor.can_access_all_branches:
        if not set(role_codes(role)) <= effective_permissions(actor):
            return None
    UserRole.objects.get_or_create(user=user, role=role, defaults={"assigned_by": actor})
    if actor is not None:
        audit.record(
            actor=actor, action=AuditAction.ROLE_ASSIGNED, target=user, branch_id=user.branch_id,
            request=request, changes={"role": role.name, "role_id": str(role.pk)},
        )
    reset_cache(user)
    return role


def remove_misfit_roles(*, actor, user, new_position, new_branch_id, request=None) -> list[Role]:
    """Rule 9: before a user changes position/branch, drop roles that will no longer fit."""
    held = list(Role.objects.filter(assignments__user=user))
    misfit = [
        r for r in held
        if r.position != new_position or (r.branch_id is not None and r.branch_id != new_branch_id)
    ]
    if misfit:
        UserRole.objects.filter(user=user, role__in=misfit).delete()
        for role in misfit:
            audit.record(
                actor=actor, action=AuditAction.ROLE_UNASSIGNED, target=user,
                branch_id=user.branch_id, request=request,
                changes={"role": role.name, "role_id": str(role.pk),
                         "reason": "No longer fits the user's position or branch."},
            )
        reset_cache(user)
    return misfit


def enforce_branch_ceiling(*, branch_ids, actor, request=None, reason="") -> int:
    """
    Rule 8: a branch role may only contain permissions that at least one ACTIVE Branch Head
    of that branch has. Extra ones are removed and audited. A branch without an active
    Branch Head is left as it is (decision E). Returns how many permissions were removed.
    """
    removed = 0
    for branch_id in sorted({b for b in branch_ids if b}, key=str):
        ceiling = branch_ceiling(branch_id)
        if ceiling is None:
            continue
        list(Role.objects.select_for_update().filter(branch_id=branch_id).values_list("pk", flat=True))
        extra = list(
            RolePermission.objects.filter(role__branch_id=branch_id)
            .exclude(permission__code__in=ceiling)
            .select_related("role", "permission")
        )
        for grant in extra:
            audit.record(
                actor=actor, action=AuditAction.ROLE_PERMISSION_AUTO_REMOVED, target=grant.role,
                branch_id=branch_id, request=request,
                changes={"role": grant.role.name, "permission": grant.permission.code, "reason": reason},
            )
        RolePermission.objects.filter(pk__in=[g.pk for g in extra]).delete()
        removed += len(extra)
    return removed
