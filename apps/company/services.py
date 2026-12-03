"""
Company branding: read (public, cached) and update (Company Admin, audited).
"""
import re

from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.audit import services as audit
from apps.audit.models import AuditAction

from . import images
from .models import DEFAULT_COLOR, SINGLETON_ID, CompanySettings

CACHE_KEY = "company:public-config"
CACHE_SECONDS = 300
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
MIN_CONTRAST = 4.5  # WCAG AA: white button text on the main color must stay readable


# ======================================================================= read
def get_settings() -> CompanySettings | None:
    return CompanySettings.objects.filter(pk=SINGLETON_ID).first()


def public_config() -> dict:
    """What every page needs (also before login). Cached; cleared on every change."""
    data = cache.get(CACHE_KEY)
    if data is not None:
        return data
    row = get_settings()
    version = row.version if row else "0"
    data = {
        "company_name": row.name if row else settings.COMPANY_NAME,
        "primary_color": row.primary_color if row else DEFAULT_COLOR,
        "logo_url": f"/api/v1/config/logo/?v={version}" if row and row.logo else None,
        "favicon_url": f"/api/v1/config/favicon/?v={version}" if row and row.favicon else None,
        "version": version,
    }
    cache.set(CACHE_KEY, data, CACHE_SECONDS)
    return data


def forget_cache() -> None:
    cache.delete(CACHE_KEY)


# ======================================================================= color
def _luminance(hex_color: str) -> float:
    def channel(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_with_white(hex_color: str) -> float:
    return 1.05 / (_luminance(hex_color) + 0.05)


def clean_color(value) -> str:
    text = str(value or "").strip()
    if not _HEX.match(text):
        raise ValidationError({"primary_color": ["Use a color like #2f5bea."]})
    text = text.lower()
    if contrast_with_white(text) < MIN_CONTRAST:
        raise ValidationError({"primary_color": [
            "This color is too light: white text on buttons would be hard to read. Choose a darker color."
        ]})
    return text


# ======================================================================= update
def _truthy(value) -> bool:
    return str(value).lower() in ("1", "true", "yes", "on")


@transaction.atomic
def update_settings(*, actor, data, files, request=None) -> CompanySettings:
    row, _ = CompanySettings.objects.select_for_update().get_or_create(
        pk=SINGLETON_ID, defaults={"name": settings.COMPANY_NAME}
    )
    changes, old_files = {}, []

    if "name" in data:
        name = " ".join(str(data["name"]).split())  # trim + single spaces
        if not name:
            raise ValidationError({"name": ["The company name is required."]})
        if len(name) > 80:
            raise ValidationError({"name": ["At most 80 characters."]})
        if name != row.name:
            changes["name"] = {"from": row.name, "to": name}
            row.name = name

    if "primary_color" in data:
        color = clean_color(data["primary_color"])
        if color != row.primary_color:
            changes["primary_color"] = {"from": row.primary_color, "to": color}
            row.primary_color = color

    logo_upload = files.get("logo")
    if logo_upload:
        picture = images.load(logo_upload, "logo")
        old_files.append(row.logo.name)
        row.logo.save("logo.png", ContentFile(images.logo_png(picture)), save=False)
        changes["logo"] = "uploaded"
        if not row.favicon_is_custom:  # favicon follows the logo until one is uploaded
            old_files.append(row.favicon.name)
            row.favicon.save("favicon.png", ContentFile(images.favicon_png(picture)), save=False)
    elif _truthy(data.get("remove_logo")) and row.logo:
        old_files.append(row.logo.name)
        row.logo = ""
        changes["logo"] = "removed"
        if not row.favicon_is_custom:
            old_files.append(row.favicon.name)
            row.favicon = ""

    favicon_upload = files.get("favicon")
    if favicon_upload:
        picture = images.load(favicon_upload, "favicon")
        old_files.append(row.favicon.name)
        row.favicon.save("favicon.png", ContentFile(images.favicon_png(picture)), save=False)
        row.favicon_is_custom = True
        changes["favicon"] = "uploaded"
    elif _truthy(data.get("remove_favicon")) and row.favicon_is_custom:
        old_files.append(row.favicon.name)
        row.favicon = ""
        row.favicon_is_custom = False
        changes["favicon"] = "removed (made from the logo again)"
        if row.logo:  # back to the favicon made from the logo
            with row.logo.open("rb") as fh:
                picture = images.load(fh, "logo")
            row.favicon.save("favicon.png", ContentFile(images.favicon_png(picture)), save=False)

    if not changes:
        return row
    row.updated_by = actor
    row.save()
    audit.record(actor=actor, action=AuditAction.COMPANY_SETTINGS_UPDATED, target=row, changes=changes,
                 request=request)

    # After the commit: delete replaced files and refresh the cached config for everyone.
    keep = {row.logo.name, row.favicon.name}
    storage = row.logo.storage

    def after_commit():
        forget_cache()
        for name in {n for n in old_files if n and n not in keep}:
            storage.delete(name)

    transaction.on_commit(after_commit)
    return row
