from django.apps import AppConfig


class ScrubConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.scrub"
    verbose_name = "Scrub engine"

    def ready(self):
        from . import downloads, services

        downloads.register("job", services.job_download)
