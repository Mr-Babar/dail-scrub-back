"""
Create demo data for local development ONLY:

    python manage.py seed_demo

Super user, a Company Admin, 2 branches, 1 Branch Head + 1 Employee in each, and example
roles from plan 01 section 11.4 (Ali / Sara). Safe to run again.
All demo accounts use the password printed at the end.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import Position, User
from apps.branches.models import Branch
from apps.rbac.models import Permission, Role, RolePermission, UserRole

DEMO_PASSWORD = "Demo-Password-2026!"
MOVED_ROLE_DESCRIPTION = "Moved automatically from features given person by person."

# name -> (position, branch name or None for a company role, permission codes, description)
DEMO_ROLES = {
    "Senior Branch Head": (
        Position.BRANCH_HEAD, None,
        ["roles.manage", "audit.view", "scrub.bla", "scrub.suppression"],
        "Can create branch roles and use BLA + Suppression.",
    ),
    "Full Scrub Branch Head": (
        Position.BRANCH_HEAD, None,
        ["roles.manage", "scrub.bla", "scrub.suppression", "scrub.voip"],
        "Can create branch roles and use all scrub features.",
    ),
    "VoIP Team": (Position.EMPLOYEE, None, ["scrub.voip"], "VoIP checks (company role)."),
    "Lahore Scrub Team": (
        Position.EMPLOYEE, "Lahore Branch", ["scrub.bla"], "BLA checks for the Lahore team.",
    ),
}
# email -> extra roles on top of the standard role of their position
DEMO_ASSIGNMENTS = {
    "head.lahore@demo.local": ["Senior Branch Head"],
    "head.karachi@demo.local": ["Full Scrub Branch Head"],
    "employee.lahore@demo.local": ["Lahore Scrub Team"],
}


class Command(BaseCommand):
    help = "Seed demo users, branches and roles (refuses to run when DEBUG is False)."

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("seed_demo only runs with DEBUG=True.")

        admin = self._users()
        roles = self._roles(admin)
        for email, names in DEMO_ASSIGNMENTS.items():
            user = User.objects.get(email=email)
            for name in names:
                UserRole.objects.get_or_create(user=user, role=roles[name], defaults={"assigned_by": admin})
        self._drop_moved_feature_roles()

        self.stdout.write(self.style.SUCCESS(f"Demo data ready. Password for every demo user: {DEMO_PASSWORD}"))

    def _users(self):
        def ensure(email, **fields):
            user = User.objects.filter(email=email).first()
            if user:
                return user
            if fields.pop("superuser", False):
                return User.objects.create_superuser(email=email, password=DEMO_PASSWORD, **fields)
            user = User.objects.create_user(email=email, password=DEMO_PASSWORD, **fields)
            if user.position != Position.COMPANY_ADMIN:
                standard = Role.objects.get(is_system=True, position=user.position)
                UserRole.objects.get_or_create(user=user, role=standard)
            return user

        ensure("superuser@demo.local", name="Super User", superuser=True)
        admin = ensure("admin@demo.local", name="Company Admin", position=Position.COMPANY_ADMIN)
        for slug, name in (("lahore", "Lahore Branch"), ("karachi", "Karachi Branch")):
            branch, _ = Branch.objects.get_or_create(name=name)
            ensure(f"head.{slug}@demo.local", name=f"{name} Head", position=Position.BRANCH_HEAD, branch=branch)
            ensure(f"employee.{slug}@demo.local", name=f"{name} Employee", position=Position.EMPLOYEE, branch=branch)
        return admin

    def _roles(self, admin):
        roles = {}
        for name, (position, branch_name, codes, description) in DEMO_ROLES.items():
            branch = Branch.objects.get(name=branch_name) if branch_name else None
            role, created = Role.objects.get_or_create(
                name=name, branch=branch,
                defaults={"position": position, "description": description, "created_by": admin},
            )
            if created:
                RolePermission.objects.bulk_create(
                    [RolePermission(role=role, permission=p) for p in Permission.objects.filter(code__in=codes)]
                )
            roles[name] = role
        return roles

    def _drop_moved_feature_roles(self):
        """The migration moved old per-person features into roles; the demo roles replace them."""
        for role in Role.objects.filter(description=MOVED_ROLE_DESCRIPTION):
            UserRole.objects.filter(role=role, user__email__endswith="@demo.local").delete()
            if not role.assignments.exists():
                role.delete()
