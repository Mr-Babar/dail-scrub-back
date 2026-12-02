from django.core.management.base import BaseCommand

from apps.rbac.sync import sync_catalog


class Command(BaseCommand):
    help = "Copy the permission catalog (apps/rbac/catalog.py) into the database. Runs after migrate too."

    def handle(self, *args, **options):
        result = sync_catalog()
        self.stdout.write(self.style.SUCCESS(f"Permissions synced: {result}"))
