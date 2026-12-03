"""
Company branding (one company -> ONE row, id = 1, enforced by the database).

Name, logo, favicon and main color. Edited by the Company Admin in the app, audited,
served to everyone (also the login page) by GET /api/v1/config/.
"""
from django.db import models
from django.db.models import Q

from apps.scrub.storage import private_storage

SINGLETON_ID = 1
DEFAULT_COLOR = "#3f68eb"


def branding_path(instance, filename):
    import uuid

    return f"branding/{uuid.uuid4().hex}.png"  # always re-encoded to PNG, new name every upload


class CompanySettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=SINGLETON_ID, editable=False)
    name = models.CharField(max_length=80)
    primary_color = models.CharField(max_length=7, default=DEFAULT_COLOR)
    logo = models.FileField(storage=private_storage, upload_to=branding_path, max_length=255, blank=True)
    favicon = models.FileField(storage=private_storage, upload_to=branding_path, max_length=255, blank=True)
    favicon_is_custom = models.BooleanField(default=False)  # False = made from the logo
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta:
        verbose_name = "company settings"
        verbose_name_plural = "company settings"
        constraints = [
            models.CheckConstraint(condition=Q(id=SINGLETON_ID), name="companysettings_single_row"),
            models.CheckConstraint(condition=~Q(name=""), name="companysettings_name_not_blank"),
            models.CheckConstraint(
                condition=Q(primary_color__regex=r"^#[0-9a-f]{6}$"), name="companysettings_color_hex"
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def version(self) -> str:
        """Changes on every save: used in asset URLs and the config ETag (cache busting)."""
        return str(int(self.updated_at.timestamp() * 1000)) if self.updated_at else "0"
