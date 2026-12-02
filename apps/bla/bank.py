"""
The Data Bank (plan 03, section 8) - writing side.

    BlaDataBank      ONE row per number for the whole company, latest status, never deleted
    BlaBranchNumber  one row per (branch, number): which branch checked it
    BlaBankCounter   counts per (scope, area code, status) -> instant totals, no COUNT(*)

Decision "option A": every branch sees the LATEST status. When a number's status changes,
the copy in BlaBranchNumber is updated for every branch that has it, and their counters move.

Everything runs inside the caller's transaction (one batch = all or nothing) and is safe with
many workers at once: new rows are detected with INSERT ... ON CONFLICT DO NOTHING RETURNING
(the unique index decides who was first), existing rows are locked in phone order.
"""
from collections import Counter

from django.db import connection

from apps.scrub.phone import AREA_SPAN

from .models import COMPANY_SCOPE


def record(*, branch_id, user_id, rows, now) -> None:
    """rows: [(phone, status, reason_id, country_id), ...] - one per phone."""
    if not rows:
        return
    rows = sorted(rows)
    phones = [r[0] for r in rows]
    status_of = {r[0]: r[1] for r in rows}
    deltas: Counter = Counter()

    with connection.cursor() as cur:
        # 1. Numbers the company has never seen: insert them.
        cur.execute(
            """
            INSERT INTO bla_databank (phone, status, reason_id, country_id,
                                      first_checked_at, last_checked_at, times_checked)
            SELECT v.phone, v.status, v.reason_id, v.country_id, %s, %s, 1
            FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::smallint[])
                 AS v(phone, status, reason_id, country_id)
            ORDER BY v.phone
            ON CONFLICT (phone) DO NOTHING
            RETURNING phone
            """,
            [now, now, phones, [r[1] for r in rows], [r[2] for r in rows], [r[3] for r in rows]],
        )
        new = {p for (p,) in cur.fetchall()}
        for p in new:
            deltas[(COMPANY_SCOPE, p // AREA_SPAN, status_of[p])] += 1

        # 2. Numbers we already had: lock them (phone order) and read the old status.
        known = [r for r in rows if r[0] not in new]
        if known:
            cur.execute(
                "SELECT phone, status FROM bla_databank WHERE phone = ANY(%s) ORDER BY phone FOR UPDATE",
                [[r[0] for r in known]],
            )
            old = dict(cur.fetchall())
            cur.execute(
                """
                UPDATE bla_databank AS d
                SET status = v.status, reason_id = v.reason_id, country_id = v.country_id,
                    last_checked_at = %s, times_checked = d.times_checked + 1
                FROM unnest(%s::bigint[], %s::smallint[], %s::smallint[], %s::smallint[])
                     AS v(phone, status, reason_id, country_id)
                WHERE d.phone = v.phone
                """,
                [now, [r[0] for r in known], [r[1] for r in known], [r[2] for r in known], [r[3] for r in known]],
            )
            changed = [p for p, _s, _r, _c in known if old.get(p) is not None and old[p] != status_of[p]]
            for p in changed:
                area = p // AREA_SPAN
                deltas[(COMPANY_SCOPE, area, old[p])] -= 1
                deltas[(COMPANY_SCOPE, area, status_of[p])] += 1
            if changed:
                # 3. Option A: the latest status for EVERY branch that has these numbers.
                cur.execute(
                    """
                    UPDATE bla_branchnumber AS b SET status = v.status
                    FROM unnest(%s::bigint[], %s::smallint[]) AS v(phone, status)
                    WHERE b.phone = v.phone AND b.status <> v.status
                    RETURNING b.branch_id, b.phone
                    """,
                    [changed, [status_of[p] for p in changed]],
                )
                for b_id, p in cur.fetchall():
                    area = p // AREA_SPAN
                    deltas[(b_id, area, old[p])] -= 1
                    deltas[(b_id, area, status_of[p])] += 1

        # 4. This branch's links: new ones count +1, existing ones get the new check date.
        cur.execute(
            """
            INSERT INTO bla_branchnumber (branch_id, phone, status, first_checked_at,
                                          last_checked_at, last_checked_by_id)
            SELECT %s, v.phone, v.status, %s, %s, %s
            FROM unnest(%s::bigint[], %s::smallint[]) AS v(phone, status)
            ORDER BY v.phone
            ON CONFLICT (branch_id, phone) DO NOTHING
            RETURNING phone
            """,
            [branch_id, now, now, user_id, phones, [r[1] for r in rows]],
        )
        linked = {p for (p,) in cur.fetchall()}
        for p in linked:
            deltas[(branch_id, p // AREA_SPAN, status_of[p])] += 1
        existing_links = [p for p in phones if p not in linked]
        if existing_links:
            cur.execute(
                """
                UPDATE bla_branchnumber SET last_checked_at = %s, last_checked_by_id = %s
                WHERE branch_id = %s AND phone = ANY(%s)
                """,
                [now, user_id, branch_id, existing_links],
            )

        _apply_counters(cur, deltas)


def _apply_counters(cur, deltas: Counter) -> None:
    items = sorted((str(scope), area, status, delta) for (scope, area, status), delta in deltas.items() if delta)
    if not items:
        return
    scopes = [i[0] for i in items]
    areas = [i[1] for i in items]
    statuses = [i[2] for i in items]
    amounts = [i[3] for i in items]
    # Rows exist first (total 0), then ONE update adds the deltas (may be negative).
    cur.execute(
        """
        INSERT INTO bla_bankcounter (scope_id, area_code, status, total)
        SELECT s, a, st, 0 FROM unnest(%s::uuid[], %s::smallint[], %s::smallint[]) AS v(s, a, st)
        ORDER BY 1, 2, 3
        ON CONFLICT DO NOTHING
        """,
        [scopes, areas, statuses],
    )
    cur.execute(
        """
        SELECT 1 FROM bla_bankcounter AS c
        JOIN unnest(%s::uuid[], %s::smallint[], %s::smallint[]) AS v(s, a, st)
          ON c.scope_id = v.s AND c.area_code = v.a AND c.status = v.st
        ORDER BY c.scope_id, c.area_code, c.status
        FOR UPDATE OF c
        """,
        [scopes, areas, statuses],
    )
    cur.execute(
        """
        UPDATE bla_bankcounter AS c SET total = c.total + v.d
        FROM unnest(%s::uuid[], %s::smallint[], %s::smallint[], %s::bigint[]) AS v(s, a, st, d)
        WHERE c.scope_id = v.s AND c.area_code = v.a AND c.status = v.st
        """,
        [scopes, areas, statuses, amounts],
    )
