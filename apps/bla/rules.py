"""
The BLA good / bad rule (plan 03, section 2.2). ONE place, used for files AND single search.

    in the suppression list                         -> flagged
    has a reason code that is not a "clean" code    -> flagged   (clean codes: BLA_CLEAN_CODES,
    otherwise                                       -> clean      default "federal-dnc")
"""
from django.conf import settings

from .models import BankStatus


def _codes(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    return [text] if text else []


def classify(phone: str, suppressed: set[str], reasons: dict) -> tuple[int, str | None]:
    """Returns (BankStatus, reason code to store)."""
    clean_codes = {c.strip().lower() for c in settings.BLA_CLEAN_CODES}
    codes = _codes(reasons.get(phone))
    bad = [c for c in codes if c.lower() not in clean_codes]
    if phone in suppressed or bad:
        return BankStatus.FLAGGED, (bad[0] if bad else (codes[0] if codes else "suppressed"))
    return BankStatus.CLEAN, (codes[0] if codes else None)
