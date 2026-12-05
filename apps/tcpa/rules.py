"""
The TCPA Litigator good / bad rule (plan 04, section 3). ONE place, used for files AND single search.

The STATUS CODES decide (`results.status_array`). `clean` and `is_bad_number` are not used,
except to spot an UNCLEAR answer (decision: unclear -> bad).

    no codes                                      -> good
    only clean codes (default: federal_dnc)       -> good
    any other code, alone or with federal_dnc     -> bad    (tcpa, troll, nra, dnc_complainers,
                                                             state_dnc, or a new unknown code)
    no codes but TCPA says it is a bad number     -> bad    ("Unclear answer")

All possible codes, from TCPA's documentation (Response fields description -> status_array):
    tcpa, troll, nra, dnc_complainers, federal_dnc, state_dnc
"""
from django.conf import settings

from apps.scrub.models import CheckStatus

LABELS = {
    "tcpa": "TCPA",
    "troll": "TCPA Troll",
    "nra": "NRA",
    "dnc_complainers": "DNC Complainers",
    "federal_dnc": "Federal DNC",
    "state_dnc": "State DNC",
}
_ORDER = {code: i for i, code in enumerate(LABELS)}
# "State DNC", "STATE_DNC", "TCPA troll" -> code (TCPA writes the same status in several styles)
_FROM_TEXT = {label.lower(): code for code, label in LABELS.items()}
_FROM_TEXT.update({code: code for code in LABELS})
_FROM_TEXT.update({"tcpa troll": "troll", "tcpa_troll": "troll"})
UNCLEAR = "Unclear answer"


def clean_codes() -> set[str]:
    return {c.strip().lower() for c in settings.TCPA_CLEAN_CODES}


def normalize_codes(values) -> list[str]:
    """Lower-case, no duplicates (TCPA can send "state_dnc" twice), stable order."""
    codes = {str(v).strip().lower() for v in (values or []) if str(v).strip()}
    return sorted(codes, key=lambda c: (_ORDER.get(c, len(_ORDER)), c))


def codes_from_text(text) -> list[str]:
    """"FEDERAL_DNC | STATE_DNC" or "State DNC | Federal DNC" -> ["federal_dnc", "state_dnc"]."""
    parts = [p.strip() for p in str(text or "").split("|") if p.strip()]
    return normalize_codes(_FROM_TEXT.get(p.lower(), p.lower().replace(" ", "_")) for p in parts)


def reason_text(codes: list[str]) -> str:
    """One readable format whatever endpoint answered: "Federal DNC | State DNC"."""
    return " | ".join(LABELS.get(c, c.replace("_", " ").title()) for c in codes)


def classify(codes: list[str], unclear: bool = False) -> tuple[int, str]:
    """Returns (CheckStatus, reason text to show / store)."""
    if not codes:
        if unclear:
            return CheckStatus.FLAGGED, UNCLEAR
        return CheckStatus.CLEAN, ""
    text = reason_text(codes)
    if all(code in clean_codes() for code in codes):
        return CheckStatus.CLEAN, text
    return CheckStatus.FLAGGED, text
