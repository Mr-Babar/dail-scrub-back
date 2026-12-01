"""
Create demo data for local development ONLY:

    python manage.py seed_demo

Super user, a Company Admin, 2 branches, and 1 Branch Head + 1 Employee in each.
All demo accounts use the password printed at the end.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import Role, User
from apps.branches.models import Branch

DEMO_PASSWORD = "Demo-Password-2026!"


class Command(BaseCommand):
    help = "Seed demo users and branches (refuses to run when DEBUG is False)."

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("seed_demo only runs with DEBUG=True.")

        def ensure_user(email, **fields):
            if User.objects.filter(email=email).exists():
                return
            creator = User.objects.create_superuser if fields.pop("superuser", False) else User.objects.create_user
            creator(email=email, password=DEMO_PASSWORD, **fields)

        ensure_user("superuser@demo.local", name="Super User", superuser=True)
        ensure_user("admin@demo.local", name="Company Admin", role=Role.COMPANY_ADMIN)

        for slug, name in (("lahore", "Lahore Branch"), ("karachi", "Karachi Branch")):
            branch, _ = Branch.objects.get_or_create(name=name)
            ensure_user(f"head.{slug}@demo.local", name=f"{name} Head", role=Role.BRANCH_HEAD, branch=branch)
            ensure_user(f"employee.{slug}@demo.local", name=f"{name} Employee", role=Role.EMPLOYEE, branch=branch)

        self.stdout.write(self.style.SUCCESS(f"Demo data ready. Password for every demo user: {DEMO_PASSWORD}"))
