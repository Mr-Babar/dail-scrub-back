from django.apps import AppConfig


class BlaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.bla"
    verbose_name = "BLA Scrub"

    def ready(self):
        from apps.scrub import downloads

        from . import services

        downloads.register("bla_bank", services.bank_download)
