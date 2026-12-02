"""
Number cleaning rules (plan 02, section 5). ONE place, used by file scans and single search.

    "(555) 123-4567"   -> 5551234567
    "+1 555 123 4567"  -> 5551234567   (symbols removed, country code 1 removed)
    "555123456"        -> invalid (too short)
    "555-ABC-4567"     -> invalid (has letters)
    ""                 -> empty (skipped)

Numbers are stored as BIGINT (8 bytes) and always shown as 10 digits (`format_phone`).
"""
from dataclasses import dataclass

from django.db import models

_REMOVE = str.maketrans("", "", " -().+\t ")
AREA_SPAN = 10_000_000  # numbers per area code (first 3 of 10 digits)
MAX_PHONE = 9_999_999_999


class RejectReason(models.IntegerChoices):
    HAS_LETTERS = 1, "has_letters"
    TOO_SHORT = 2, "too_short"
    TOO_LONG = 3, "too_long"


@dataclass(frozen=True, slots=True)
class Cleaned:
    phone: int | None = None
    reason: RejectReason | None = None
    empty: bool = False


EMPTY = Cleaned(empty=True)


def clean_phone(raw) -> Cleaned:
    if raw is None:
        return EMPTY
    if isinstance(raw, bool):
        return Cleaned(reason=RejectReason.HAS_LETTERS)
    if isinstance(raw, float):  # Excel numeric cell, e.g. 5551234567.0
        if not raw.is_integer():
            return Cleaned(reason=RejectReason.HAS_LETTERS)
        raw = int(raw)
    text = str(raw).strip()
    if not text:
        return EMPTY
    digits = text.translate(_REMOVE)
    if not digits:
        return Cleaned(reason=RejectReason.TOO_SHORT)
    if not (digits.isascii() and digits.isdigit()):
        return Cleaned(reason=RejectReason.HAS_LETTERS)
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) < 10:
        return Cleaned(reason=RejectReason.TOO_SHORT)
    if len(digits) > 10:
        return Cleaned(reason=RejectReason.TOO_LONG)
    return Cleaned(phone=int(digits))


def format_phone(phone: int) -> str:
    return f"{phone:010d}"


def area_code_of(phone: int) -> int:
    return phone // AREA_SPAN


def prefix_range(prefix: str) -> tuple[int, int]:
    """"555" -> (5550000000, 5559999999): a "starts with" search that uses the index."""
    if not (prefix.isascii() and prefix.isdigit()) or not 1 <= len(prefix) <= 10:
        raise ValueError("prefix must be 1-10 digits")
    scale = 10 ** (10 - len(prefix))
    low = int(prefix) * scale
    return low, low + scale - 1


def area_range(area_code: int) -> tuple[int, int]:
    low = area_code * AREA_SPAN
    return low, low + AREA_SPAN - 1
