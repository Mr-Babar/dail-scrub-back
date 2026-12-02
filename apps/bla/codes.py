"""
Reason / country codes <-> 2-byte ids. The tables are tiny and only grow, so they are
remembered in memory per process.

Ids are created OUTSIDE the batch transaction (autocommit), so a rolled-back batch can
never leave an id in memory that does not exist in the database.
"""
from collections.abc import Iterable

from django.db import connection

_TABLES = {"reason": "bla_blareason", "country": "bla_blacountry"}
_by_code: dict[str, dict[str, int]] = {"reason": {}, "country": {}}
_by_id: dict[str, dict[int, str]] = {"reason": {}, "country": {}}


def _norm(code) -> str | None:
    if code is None:
        return None
    text = str(code).strip()[:64]
    return text or None


def ids_for(kind: str, codes: Iterable) -> dict[str, int]:
    known = _by_code[kind]
    wanted = {c for c in (_norm(x) for x in codes) if c}
    missing = sorted(wanted - known.keys())
    if missing:
        table = _TABLES[kind]
        with connection.cursor() as cur:
            cur.execute(
                f"INSERT INTO {table} (code, created_at) SELECT c, now() FROM unnest(%s::text[]) AS c "
                "ON CONFLICT (code) DO NOTHING",
                [missing],
            )
            cur.execute(f"SELECT id, code FROM {table} WHERE code = ANY(%s)", [missing])
            for pk, code in cur.fetchall():
                known[code] = pk
                _by_id[kind][pk] = code
    return {c: known[c] for c in wanted}


def id_for(kind: str, code) -> int | None:
    code = _norm(code)
    return ids_for(kind, [code]).get(code) if code else None


def code_for(kind: str, pk: int | None) -> str:
    if pk is None:
        return ""
    names = _by_id[kind]
    if pk not in names:
        with connection.cursor() as cur:
            cur.execute(f"SELECT id, code FROM {_TABLES[kind]}")
            for row_id, code in cur.fetchall():
                names[row_id] = code
                _by_code[kind][code] = row_id
    return names.get(pk, "")


def forget() -> None:
    """Tests: rolled-back test transactions remove rows this cache may remember."""
    for kind in _TABLES:
        _by_code[kind].clear()
        _by_id[kind].clear()
