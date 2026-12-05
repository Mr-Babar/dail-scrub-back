"""
TCPA reason texts ("Federal DNC | State DNC") <-> 2-byte ids.
The table is tiny and only grows, so it is remembered in memory per process.

Ids are created OUTSIDE the batch transaction (autocommit), so a rolled-back batch can never
leave an id in memory that does not exist in the database (same rule as apps/bla/codes.py).
"""
from collections.abc import Iterable

from django.db import connection

TABLE = "tcpa_tcpacode"
_by_code: dict[str, dict[str, int]] = {}
_by_id: dict[int, str] = {}


def _norm(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()[:150]
    return text or None


def ids_for(kind: str, values: Iterable) -> dict[str, int]:
    known = _by_code.setdefault(kind, {})
    wanted = {v for v in (_norm(x) for x in values) if v}
    missing = sorted(wanted - known.keys())
    if missing:
        with connection.cursor() as cur:
            cur.execute(
                f"INSERT INTO {TABLE} (kind, code, created_at) SELECT %s, c, now() FROM unnest(%s::text[]) AS c "
                "ON CONFLICT (kind, code) DO NOTHING",
                [kind, missing],
            )
            cur.execute(f"SELECT id, code FROM {TABLE} WHERE kind = %s AND code = ANY(%s)", [kind, missing])
            for pk, code in cur.fetchall():
                known[code] = pk
                _by_id[pk] = code
    return {v: known[v] for v in wanted}


def id_for(kind: str, value) -> int | None:
    value = _norm(value)
    return ids_for(kind, [value]).get(value) if value else None


def text_for(pk: int | None) -> str:
    if pk is None:
        return ""
    if pk not in _by_id:
        with connection.cursor() as cur:
            cur.execute(f"SELECT id, kind, code FROM {TABLE}")
            for row_id, kind, code in cur.fetchall():
                _by_id[row_id] = code
                _by_code.setdefault(kind, {})[code] = row_id
    return _by_id.get(pk, "")


def forget() -> None:
    """Tests: rolled-back test transactions remove rows this cache may remember."""
    _by_code.clear()
    _by_id.clear()
