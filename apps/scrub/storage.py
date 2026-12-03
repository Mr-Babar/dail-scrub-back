"""
Private file storage for uploads and exports (see "Md files/media-setup.md").

ONE switch in .env:
    STORAGE_BACKEND=local   -> files on this server's disk (SCRUB_STORAGE_ROOT)
    STORAGE_BACKEND=s3      -> private, encrypted S3 bucket (AWS_* settings)

Either way: random file names, never a public URL, downloads only through the app's
one-time links (access is checked again before a single byte is sent).
"""
import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager

from django.conf import settings
from django.core.files.storage import FileSystemStorage, storages
from django.utils import timezone
from django.utils.functional import LazyObject, empty


class PrivateFileSystemStorage(FileSystemStorage):
    """Local disk. The folder is read from settings EVERY time (not once at start-up),
    so tests and settings changes always point to the right folder."""

    def __init__(self):
        super().__init__(base_url=None)

    @property
    def base_location(self):
        return str(settings.SCRUB_STORAGE_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):  # never a URL: files are only sent through one-time links
        raise NotImplementedError("Private files have no public URL.")


class _PrivateStorage(LazyObject):
    """Chosen on first use: S3 when STORAGE_BACKEND=s3, otherwise the local disk."""

    def _setup(self):
        if settings.STORAGE_BACKEND == "s3":
            self._wrapped = storages["private"]
        else:
            self._wrapped = PrivateFileSystemStorage()


_private = _PrivateStorage()


def private_storage():
    # Model fields call this once at start-up; the lazy object decides later, on first use.
    return _private


def reset_private_storage():
    """Tests: forget the chosen backend (e.g. after switching STORAGE_BACKEND)."""
    _private._wrapped = empty


def upload_path(instance, filename):
    """Random name; the user's file name is only kept in the database."""
    ext = "xlsx" if filename.lower().endswith(".xlsx") else "csv"
    return f"scrub/{timezone.now():%Y/%m/%d}/{uuid.uuid4().hex}.{ext}"


@contextmanager
def local_copy(fieldfile, suffix=""):
    """A path on THIS machine for a stored file.

    Local disk: the real path, no copy. S3: the file is downloaded to a temp file
    (deleted afterwards) - readers like openpyxl need a seekable local file.
    """
    try:
        path = fieldfile.storage.path(fieldfile.name)
    except NotImplementedError:
        path = None
    if path is not None:
        yield path
        return
    fd, temp = tempfile.mkstemp(suffix=suffix, prefix="scrub-")
    try:
        with os.fdopen(fd, "wb") as out, fieldfile.storage.open(fieldfile.name, "rb") as src:
            shutil.copyfileobj(src, out, length=8 * 1024 * 1024)
        yield temp
    finally:
        if os.path.exists(temp):
            os.remove(temp)
