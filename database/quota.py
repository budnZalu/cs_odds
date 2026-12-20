"""One durable REST budget for both API-SPORT bookmaker feeds."""

import sqlite3

DAY_MS = 86_400_000
REFRESH_COST = 4  # CS2 and tennis, each with prematch and LIVE.


def reserve(db: sqlite3.Connection, limit: int, now: int, amount: int = 1) -> int:
    """Reserve before sending. Return milliseconds to wait, or zero on success."""
    if amount < 1:
        raise ValueError("Invalid request count")
    limit = min(limit, 100)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM api_sport_requests WHERE reserved_ms<=?", (now - DAY_MS,))
        pause = db.execute("SELECT until_ms FROM api_sport_pause WHERE id=1").fetchone()
        if pause and pause[0] > now:
            return pause[0] - now
        if limit < amount:
            return DAY_MS
        # If the user lowered the limit, wait until enough reservations have expired.
        count = db.execute("SELECT count(*) FROM api_sport_requests").fetchone()[0]
        if count + amount > limit:
            row = db.execute(
                "SELECT reserved_ms FROM api_sport_requests ORDER BY reserved_ms LIMIT 1 OFFSET ?",
                (count + amount - limit - 1,),
            ).fetchone()
            return row[0] + DAY_MS - now
        db.executemany("INSERT INTO api_sport_requests VALUES(?)", [(now,)] * amount)
        return 0
