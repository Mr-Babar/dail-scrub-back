"""
The list of scrub features and their checkers (plan 03, section 4).

The engine (upload, cleaning, batches, progress, cancel, downloads) never knows HOW a
feature checks numbers. Each feature gives one checker:

    checker.check(phones, ctx) -> CheckOutcome     (reads + API calls, NO open transaction)
    outcome.save()                                 (called by the engine INSIDE its transaction)

Adding Suppression later = a new app with a checker + one line in FEATURES.
"""
from dataclasses import dataclass, field
from importlib import import_module

from .models import CheckStatus


@dataclass(frozen=True)
class FeatureDef:
    code: str  # value stored in ScrubJob.features
    permission: str  # RBAC code the user needs
    label: str
    checker_path: str | None  # None = not built yet
    # columns of scrub_jobnumber written for this feature
    status_column: str
    detail_columns: tuple[str, ...] = ()
    from_cache_column: str | None = None  # where "database or paid API" is stored

    @property
    def available(self) -> bool:
        return self.checker_path is not None


FEATURES: dict[str, FeatureDef] = {
    "bla": FeatureDef(
        code="bla",
        permission="scrub.bla",
        label="BLA Scrub",
        checker_path="apps.bla.checker.BlaChecker",
        status_column="bla_status",
        detail_columns=("bla_reason_id", "bla_country_id"),
        from_cache_column="bla_from_cache",
    ),
    "tcpa": FeatureDef(
        code="tcpa",
        permission="scrub.tcpa",
        label="TCPA Litigator",
        checker_path="apps.tcpa.checker.TcpaChecker",
        status_column="tcpa_status",
        detail_columns=("tcpa_reason_id",),
        from_cache_column="tcpa_from_cache",
    ),
    "tcpa_blacklist": FeatureDef(
        code="tcpa_blacklist", permission="scrub.tcpa_blacklist", label="TCPA Blacklist",
        checker_path=None, status_column="tcpab_status",  # waiting for a new API key (plan 04)
    ),
    "suppression": FeatureDef(
        code="suppression", permission="scrub.suppression", label="Suppression Check",
        checker_path=None, status_column="suppression_status",
    ),
    "voip": FeatureDef(
        code="voip", permission="scrub.voip", label="VoIP Check",
        checker_path=None, status_column="voip_status",
    ),
}


@dataclass(frozen=True, slots=True)
class PhoneResult:
    status: int  # CheckStatus
    details: tuple = ()  # values for FeatureDef.detail_columns, same order
    from_cache: bool | None = None  # True = database (free), False = paid API


@dataclass
class CheckContext:
    job_id: str
    branch_id: str
    user_id: str
    contact_name: str = ""  # single search only: "search by name and number" (TCPA)


@dataclass
class CheckOutcome:
    results: dict[int, PhoneResult]
    _save: object = field(default=None, repr=False)

    def save(self) -> None:
        if self._save is not None:
            self._save()


def error_result(feature: FeatureDef) -> PhoneResult:
    return PhoneResult(status=CheckStatus.ERROR, details=(None,) * len(feature.detail_columns))


_instances: dict[str, object] = {}


def checker_for(code: str):
    feature = FEATURES[code]
    if not feature.available:
        raise LookupError(code)
    if code not in _instances:
        module, _, name = feature.checker_path.rpartition(".")
        _instances[code] = getattr(import_module(module), name)()
    return _instances[code]
