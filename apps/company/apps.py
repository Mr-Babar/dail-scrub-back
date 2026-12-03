from django.apps import AppConfig


class CompanyConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.company"
    verbose_name = "Company settings"

    def ready(self):
        # Django admin header follows the company name saved in the app (no restart needed).
        from django.contrib import admin

        from . import services

        original = admin.site.each_context

        def each_context(request):
            context = original(request)
            name = services.public_config()["company_name"]
            context.update(site_header=f"{name} administration", site_title=f"{name} admin")
            return context

        admin.site.each_context = each_context
