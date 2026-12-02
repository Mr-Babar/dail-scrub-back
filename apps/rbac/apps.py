from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _sync_after_migrate(sender, **kwargs):
    from .sync import sync_catalog

    sync_catalog()


class RbacConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.rbac"
    verbose_name = "Access control"

    def ready(self):
        # Runs after every `migrate` (also for the test database).
        post_migrate.connect(_sync_after_migrate, sender=self, dispatch_uid="rbac_sync_catalog")
