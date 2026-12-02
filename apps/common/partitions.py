"""
PostgreSQL partition helpers (plan 03, section 5A).

Big tables are split into parts ("partitions"):
  * DAY partitions  - temporary data. Cleanup = drop a whole day (instant, no slow DELETE).
  * HASH partitions - forever data, split by phone number into N equal parts.

Partition names: `<parent>_pYYYYMMDD` (day) and `<parent>_hNN` (hash).
Table names here always come from code constants, never from user input.
"""
import datetime as dt
import logging
import re

from django.db import connection, transaction

log = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")
_DAY_SUFFIX = re.compile(r"_p(\d{8})$")


def _check(name: str) -> str:
    if not _SAFE_NAME.match(name):
        raise ValueError(f"unsafe table name: {name!r}")
    return name


def day_partition_name(parent: str, day: dt.date) -> str:
    return f"{_check(parent)}_p{day:%Y%m%d}"


def create_day_partitions(parent: str, first_day: dt.date, days: int) -> list[str]:
    """Create day partitions [first_day, first_day + days). Safe to call any number of times."""
    _check(parent)
    created = []
    with transaction.atomic(), connection.cursor() as cur:
        # One creator at a time per parent table (several workers may call this together).
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"partitions:{parent}"])
        for offset in range(days):
            day = first_day + dt.timedelta(days=offset)
            name = day_partition_name(parent, day)
            cur.execute("SELECT to_regclass(%s)", [name])
            if cur.fetchone()[0] is not None:
                continue
            cur.execute(
                f'CREATE TABLE "{name}" PARTITION OF "{parent}" '
                f"FOR VALUES FROM (%s) TO (%s)",
                [day, day + dt.timedelta(days=1)],
            )
            created.append(name)
    if created:
        log.info("partitions created parent=%s %s", parent, created)
    return created


_known_days: set[tuple[str, dt.date]] = set()


def ensure_day_partition(parent: str, day: dt.date) -> None:
    """Make sure `day` has a partition (cheap: remembered per process)."""
    if (parent, day) in _known_days:
        return
    create_day_partitions(parent, day, 1)
    _known_days.add((parent, day))


def forget_known_partitions() -> None:
    """Tests: the test transaction rollback removes partitions created inside it."""
    _known_days.clear()


def day_partitions(parent: str) -> list[tuple[str, dt.date]]:
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname FROM pg_inherits i
            JOIN pg_class c ON c.oid = i.inhrelid
            JOIN pg_class p ON p.oid = i.inhparent
            WHERE p.relname = %s
            """,
            [_check(parent)],
        )
        out = []
        for (name,) in cur.fetchall():
            m = _DAY_SUFFIX.search(name)
            if m:
                out.append((name, dt.datetime.strptime(m.group(1), "%Y%m%d").date()))
        return sorted(out, key=lambda x: x[1])


def drop_day_partitions_before(parent: str, keep_from: dt.date) -> list[str]:
    """Drop every day partition older than `keep_from`. Instant, whatever the row count."""
    dropped = []
    for name, day in day_partitions(parent):
        if day >= keep_from:
            continue
        with transaction.atomic(), connection.cursor() as cur:
            # Never wait long for a lock: if a query is using the table, try again next run.
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(f'DROP TABLE IF EXISTS "{_check(name)}"')
        dropped.append(name)
        _known_days.discard((parent, day))
    if dropped:
        log.info("partitions dropped parent=%s %s", parent, dropped)
    return dropped


def hash_partitions_sql(parent: str, count: int, storage: str = "") -> str:
    """SQL creating `count` hash partitions (used in migrations)."""
    _check(parent)
    with_clause = f" WITH ({storage})" if storage else ""
    return "\n".join(
        f'CREATE TABLE "{parent}_h{i:02d}" PARTITION OF "{parent}" '
        f"FOR VALUES WITH (MODULUS {count}, REMAINDER {i}){with_clause};"
        for i in range(count)
    )


def require_postgresql(schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        raise RuntimeError(
            "The scrub and BLA apps need PostgreSQL (partitioned tables, COPY). "
            "Set DB_ENGINE=postgres in .env."
        )
