"""
Read uploaded CSV / .xlsx files ROW BY ROW (constant memory, any file size).

Also the upload safety checks: real file content (not only the name), zip-bomb guard
for .xlsx, header detection and the preview shown before the user picks a column.
"""
import csv
import hashlib
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass

from charset_normalizer import from_bytes
from django.conf import settings

from .exceptions import InvalidFile
from .models import FileType
from .phone import clean_phone

PREVIEW_ROWS = 5
_SNIFF_BYTES = 64 * 1024
_ZIP_MAGIC = b"PK\x03\x04"
csv.field_size_limit(1024 * 1024)


@dataclass
class Inspected:
    file_type: str
    sha256: str
    has_header: bool
    columns: list[str]
    preview: list[list[str]]


# ----------------------------------------------------------------------- upload checks
def detect_type(name: str, head: bytes) -> str:
    lower = name.lower()
    if lower.endswith(".xlsx"):
        if not head.startswith(_ZIP_MAGIC):
            raise InvalidFile("This is not a real .xlsx file.")
        return FileType.XLSX
    if lower.endswith(".csv"):
        if head.startswith(_ZIP_MAGIC) or b"\x00" in head:
            raise InvalidFile("This is not a text CSV file.")
        return FileType.CSV
    raise InvalidFile("Only .csv and .xlsx files are allowed.")


def check_xlsx_zip(fileobj) -> None:
    """Reject broken files and 'zip bombs' (tiny file that unpacks to gigabytes)."""
    limit = settings.SCRUB_MAX_XLSX_UNPACKED_MB * 1024 * 1024
    try:
        with zipfile.ZipFile(fileobj) as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                raise InvalidFile("This .xlsx file has no workbook.")
            unpacked = sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile:
        raise InvalidFile("This .xlsx file is broken.") from None
    if unpacked > limit:
        raise InvalidFile("This .xlsx file is too big when unpacked.")
    fileobj.seek(0)


def sha256_of(fileobj) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: fileobj.read(1024 * 1024), b""):
        digest.update(chunk)
    fileobj.seek(0)
    return digest.hexdigest()


def inspect_upload(uploaded) -> Inspected:
    """Validate an uploaded file and read its columns + preview. Raises InvalidFile."""
    max_bytes = settings.SCRUB_MAX_FILE_MB * 1024 * 1024
    if uploaded.size == 0:
        raise InvalidFile("The file is empty.")
    if uploaded.size > max_bytes:
        raise InvalidFile(f"The file is bigger than {settings.SCRUB_MAX_FILE_MB} MB.")
    uploaded.seek(0)
    head = uploaded.read(_SNIFF_BYTES)
    uploaded.seek(0)
    file_type = detect_type(uploaded.name, head)
    if file_type == FileType.XLSX:
        check_xlsx_zip(uploaded)
    digest = sha256_of(uploaded)

    rows = []
    reader = _iter_raw(uploaded, file_type, head=head)
    try:
        for row in reader:
            rows.append(row)
            if len(rows) > PREVIEW_ROWS:
                break
    except InvalidFile:
        raise
    except Exception:  # openpyxl / csv errors on a corrupt file
        raise InvalidFile("The file could not be read.") from None
    finally:
        reader.close()  # releases the CSV wrapper / workbook before we rewind
        uploaded.seek(0)
    rows = [r for r in rows if any(_text(v) for v in r)]
    if not rows:
        raise InvalidFile("The file has no rows.")

    has_header = not any(clean_phone(v).phone is not None for v in rows[0])
    width = max(len(r) for r in rows)
    if has_header:
        columns = [_text(v) or f"Column {i + 1}" for i, v in enumerate(rows[0])]
        columns += [f"Column {i + 1}" for i in range(len(columns), width)]
        data = rows[1:]
    else:
        columns = [f"Column {i + 1}" for i in range(width)]
        data = rows
    preview = [[_text(v)[:64] for v in r] for r in data[:PREVIEW_ROWS]]
    return Inspected(file_type, digest, has_header, [c[:100] for c in columns], preview)


# ----------------------------------------------------------------------- reading rows
def iter_rows(path: str, file_type: str) -> Iterator[list]:
    with open(path, "rb") as fh:
        head = fh.read(_SNIFF_BYTES)
        fh.seek(0)
        yield from _iter_raw(fh, file_type, head=head)


def _iter_raw(fileobj, file_type: str, *, head: bytes) -> Iterator[list]:
    if file_type == FileType.XLSX:
        yield from _iter_xlsx(fileobj)
    else:
        yield from _iter_csv(fileobj, head)


def _iter_csv(fileobj, head: bytes) -> Iterator[list]:
    encoding = _detect_encoding(head)
    text = io.TextIOWrapper(fileobj, encoding=encoding, errors="replace", newline="")
    try:
        yield from csv.reader(text)
    finally:
        text.detach()  # keep the underlying file open for the caller


def _iter_xlsx(fileobj) -> Iterator[list]:
    from openpyxl import load_workbook

    wb = load_workbook(fileobj, read_only=True, data_only=True)
    try:
        if not wb.worksheets:
            return
        for row in wb.worksheets[0].iter_rows(values_only=True):
            yield list(row)
    finally:
        wb.close()


def _detect_encoding(head: bytes) -> str:
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        head.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    best = from_bytes(head).best()
    return best.encoding if best else "utf-8"


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def cell_text(value) -> str:
    return _text(value)
