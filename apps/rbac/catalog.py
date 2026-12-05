"""
THE list of permissions. Source of truth, reviewed in Git.

After every `migrate` this list is copied into the database (apps/rbac/sync.py):
  * new codes are created and added to the standard role of their `default_positions`,
  * changed names/descriptions are updated,
  * codes removed from this list are switched OFF (never deleted, audit stays readable).

Per permission:
  * `allowed_positions` - which kind of role may CONTAIN it (a role is made for one position).
                          Empty = Company Admin only (never inside any role).
  * `default_positions` - put into the standard role of that position when the code is new.
  * `is_feature`        - a scrub feature (plan 02). Features live inside roles like anything else.

Adding a future feature = one line here + `migrate`.
Company Admin and the Super User always hold EVERY active permission.
"""
from dataclasses import dataclass, field

from apps.accounts.models import Position

BH, EMP = Position.BRANCH_HEAD, Position.EMPLOYEE


class Category:
    USERS = "users"
    ACCESS = "access"
    BRANCHES = "branches"
    AUDIT = "audit"
    FEATURE = "feature"
    SCRUB = "scrub"
    BLA = "bla"
    COMPANY = "company"

    choices = [
        (USERS, "Users"),
        (ACCESS, "Roles & access"),
        (BRANCHES, "Branches"),
        (AUDIT, "Audit"),
        (FEATURE, "Scrub features"),
        (SCRUB, "Scrub jobs"),
        (BLA, "BLA Data Bank"),
        (COMPANY, "Company"),
    ]


@dataclass(frozen=True)
class PermissionDef:
    code: str
    name: str
    description: str
    category: str
    is_feature: bool = False
    default_positions: frozenset = field(default_factory=frozenset)
    allowed_positions: frozenset = field(default_factory=frozenset)


def _p(code, name, description, category, *, default=(), allowed=(), feature=False):
    return PermissionDef(
        code=code,
        name=name,
        description=description,
        category=category,
        is_feature=feature,
        default_positions=frozenset(default),
        allowed_positions=frozenset(allowed),
    )


CATALOG: tuple[PermissionDef, ...] = (
    # ---- users (Branch Head: own branch + employees only, enforced by scope + hierarchy)
    _p("users.view", "View users", "See the users list and user details.", Category.USERS,
       default=[BH], allowed=[BH]),
    _p("users.create", "Create users", "Create users below your own position.", Category.USERS,
       default=[BH], allowed=[BH]),
    _p("users.update", "Edit users", "Edit name, position or branch of users below you.",
       Category.USERS, default=[BH], allowed=[BH]),
    _p("users.deactivate", "Activate / deactivate users",
       "Switch users below you on or off.", Category.USERS, default=[BH], allowed=[BH]),
    # ---- roles & access
    _p("roles.view", "View roles", "See company roles and your branch's roles.", Category.ACCESS,
       default=[BH], allowed=[BH]),
    _p("roles.manage", "Create and edit roles",
       "Create, edit and delete roles (Branch Head: branch roles of own branch, "
       "with permissions you have).", Category.ACCESS, allowed=[BH]),
    _p("roles.assign", "Give roles",
       "Give or take roles from users below you (only roles whose permissions you have).",
       Category.ACCESS, default=[BH], allowed=[BH]),
    # ---- branches
    _p("branches.view", "View branches", "See your branch (Company Admin: all branches).",
       Category.BRANCHES, default=[BH, EMP], allowed=[BH, EMP]),
    _p("branches.manage", "Manage branches", "Create, edit and switch off branches.",
       Category.BRANCHES),
    # ---- audit
    _p("audit.view", "View audit log", "See who changed what (Branch Head: own branch only).",
       Category.AUDIT, allowed=[BH]),
    # ---- scrub features (plan 02). Never default: a new user starts with no features.
    _p("scrub.bla", "BLA Scrub", "Check numbers against the Blacklist Alliance.",
       Category.FEATURE, feature=True, allowed=[BH, EMP]),
    _p("scrub.tcpa", "TCPA Litigator", "Check numbers against the TCPA Litigator List (search by number, "
       "or by name and number).", Category.FEATURE, feature=True, allowed=[BH, EMP]),
    _p("scrub.tcpa_blacklist", "TCPA Blacklist", "Check numbers against the TCPA Blacklist.",
       Category.FEATURE, feature=True, allowed=[BH, EMP]),
    _p("scrub.suppression", "Suppression Check", "Check numbers against the client's DNC list.",
       Category.FEATURE, feature=True, allowed=[BH, EMP]),
    _p("scrub.voip", "VoIP Check", "Check whether numbers are VoIP lines.",
       Category.FEATURE, feature=True, allowed=[BH, EMP]),
    # ---- scrub jobs
    _p("scrub.jobs.view", "View all branch jobs",
       "See every scrub job of your branch, not only your own. "
       "Everyone who can scrub always sees their own jobs.",
       Category.SCRUB, default=[BH, EMP], allowed=[BH, EMP]),
    _p("scrub.jobs.download", "Download results", "Download scrub result files.",
       Category.SCRUB, default=[BH, EMP], allowed=[BH, EMP]),
    # ---- company settings (Company Admin only: no position may hold it in a role)
    _p("company.manage", "Company settings", "Change the company name, logo, favicon and main color.",
       Category.COMPANY),
    # ---- BLA Data Bank (plan 03)
    _p("bla.bank.view", "View Data Bank",
       "See the BLA Data Bank: numbers your branch checked, with the latest status.",
       Category.BLA, default=[BH], allowed=[BH, EMP]),
    _p("bla.bank.download", "Download Data Bank", "Download the BLA Data Bank as a CSV file.",
       Category.BLA, allowed=[BH, EMP]),
    _p("bla.usage.view", "See API usage and cost",
       "See \"from database vs from API\" counts on jobs and the API usage page (BLA and TCPA).",
       Category.BLA, allowed=[BH]),
)

BY_CODE: dict[str, PermissionDef] = {p.code: p for p in CATALOG}
ALL_CODES: frozenset[str] = frozenset(BY_CODE)
FEATURE_CODES: frozenset[str] = frozenset(p.code for p in CATALOG if p.is_feature)
ROLE_POSITIONS = (BH, EMP)  # roles exist for these positions; Company Admin needs none


def allowed_codes(position) -> frozenset[str]:
    """Codes a role made for `position` may contain."""
    return frozenset(c for c, p in BY_CODE.items() if position in p.allowed_positions)


def default_codes(position) -> frozenset[str]:
    return frozenset(c for c, p in BY_CODE.items() if position in p.default_positions)


assert len(BY_CODE) == len(CATALOG), "duplicate permission code in catalog"
for _perm in CATALOG:
    assert _perm.default_positions <= _perm.allowed_positions, f"{_perm.code}: default not allowed"
    assert not (_perm.is_feature and _perm.default_positions), f"{_perm.code}: features start off"
