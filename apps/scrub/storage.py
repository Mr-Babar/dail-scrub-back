"""Private file storage: uploaded files are never inside a public/static folder."""
import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils import timezone


def private_storage():
    # Callable: reads the setting when used (tests point it to a temp folder).
    return FileSystemStorage(location=settings.SCRUB_STORAGE_ROOT, base_url=None)


def upload_path(instance, filename):
    """Random name; the user's file name is only kept in the database."""
    ext = "xlsx" if filename.lower().endswith(".xlsx") else "csv"
    return f"scrub/{timezone.now():%Y/%m/%d}/{uuid.uuid4().hex}.{ext}"
