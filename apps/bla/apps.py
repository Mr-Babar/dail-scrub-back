from django.apps import AppConfig


class BlaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.bla"
    verbose_name = "BLA Scrub"

    def ready(self):
        from apps.scrub import downloads

        from . import exports

        downloads.register("bla_export", exports.export_download)
