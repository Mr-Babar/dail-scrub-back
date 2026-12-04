"""
The BLA good / bad rule. ONE place, used for files AND single search.
Same logic as the old project (bla_number_bank): the REASON decides.

    reason empty                                   -> good (clean)
    reason only "federal-dnc"                      -> good (clean)
    any other reason (alone, or with federal-dnc)  -> bad  (flagged)

    "federal-dnc"               -> good
    "florida-dnc,federal-dnc"   -> bad
    "florida-dnc"               -> bad
    ""  / no reason             -> good

BLA can send several reasons in one text ("florida-dnc,federal-dnc"): it is split, and EVERY
reason must be a clean code (BLA_CLEAN_CODES, default "federal-dnc") for the number to be good.
The "supression" list is NOT used: BLA puts every matched number there, also good ones.
The full reason text is kept for the screen and the CSV.
"""
import re

from django.conf import settings

from .models import BankStatus

_SPLIT = re.compile(r"[,;|]")


def clean_codes() -> set[str]:
    return {c.strip().lower() for c in settings.BLA_CLEAN_CODES}


def reason_text(value) -> str:
    """The reason as one text: "florida-dnc,federal-dnc" (a list is joined with commas)."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def reason_codes(text: str) -> list[str]:
    return [part.strip().lower() for part in _SPLIT.split(text) if part.strip()]


def classify(phone: str, suppressed: set[str], reasons: dict) -> tuple[int, str | None]:
    """Returns (BankStatus, reason text to store). `suppressed` is not used (see above)."""
    text = reason_text(reasons.get(phone))
    codes = reason_codes(text)
    if not codes:
        return BankStatus.CLEAN, None
    if all(code in clean_codes() for code in codes):
        return BankStatus.CLEAN, text
    return BankStatus.FLAGGED, text
