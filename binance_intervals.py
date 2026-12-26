"""Independent forward-only BTC index forecasts. No wallet or orders."""

from .signals import accuracy
from .binance_wave import HIGH_ZONE, LOW_ZONE

DURATION = 600
OFFSETS = (0, 210, 420)
SCHEMA = """
CREATE TABLE IF NOT EXISTS interval_epoch(id INTEGER PRIMARY KEY, first_slot INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS interval_calls(
    start INTEGER PRIMARY KEY,
    captured REAL NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('up','down')),
    method TEXT NOT NULL,
    votes INTEGER,
    caution TEXT,
    entry REAL NOT NULL,
    entry_at REAL NOT NULL,
    settle REAL,
    settle_at REAL,
    CHECK(captured < start AND captured >= start-6),
    CHECK(entry_at>=start AND entry_at<start+1),
    CHECK(settle_at IS NULL OR (settle_at>=start+600 AND settle_at<start+601))
);
"""


def slot(at):
    base = int(at) // DURATION * DURATION
    return base + max(x for x in OFFSETS if base + x <= at)


def next_slot(at):
    base = int(at) // DURATION * DURATION
    return base + next(x for x in (*OFFSETS, DURATION) if base + x > at)


def forecast(snapshot, model_side, price, reference):
    # Qualified wave first. Weak directional calls remain visibly flagged.
    f = snapshot or {}
    loc = f.get("loc")
    if loc is None:
        return None, None

    def at_extreme(side):
        return (side == "up" and loc <= LOW_ZONE) or (side == "down" and loc >= HIGH_ZONE)

    bias = f.get("bias")
    if f.get("side"):
        if at_extreme(f["side"]):
            return f["side"], "wave"
    if bias:
        side = "up" if bias > 0 else "down"
        if at_extreme(side):
            return side, "votes"
    if model_side:
        if at_extreme(model_side):
            return model_side, "index"
    if reference and price != reference:
        side = "up" if price > reference else "down"
        if at_extreme(side):
            return side, "momentum"
    return None, None


def record(db, start, at, price, pending):
    db.execute(
        """UPDATE interval_calls SET settle=?,settle_at=?
                  WHERE start=? AND settle_at IS NULL""",
        (price, at, start - DURATION),
    )
    if pending and pending[0] == start:
        db.execute(
            """INSERT OR IGNORE INTO interval_calls
            (start,captured,side,method,votes,caution,entry,entry_at) VALUES (?,?,?,?,?,?,?,?)""",
            (*pending, price, at),
        )


def review(db, now):
    rows = db.execute(
        """
        WITH scored AS (
          SELECT *, start+600 AS end, start%600 AS offset,
            CASE WHEN settle>entry THEN 'up' WHEN settle<entry THEN 'down'
                 WHEN settle=entry THEN 'tie' END AS actual,
            CASE WHEN settle<>entry THEN (settle>entry)=(side='up') END AS hit
          FROM interval_calls
        )
        SELECT *, count(hit) OVER (ORDER BY start) AS samples,
                  coalesce(sum(hit) OVER (ORDER BY start),0) AS hits
        FROM scored ORDER BY start DESC LIMIT 100"""
    ).fetchall()
    rows = [dict(r) for r in rows]
    for r in rows:
        r["accuracy"] = r["hits"] / r["samples"] if r["samples"] else None
    groups = {}
    for off, n, h in db.execute(
        """SELECT start%600,count(*),sum((settle>entry)=(side='up'))
          FROM interval_calls WHERE settle<>entry GROUP BY start%600"""
    ):
        groups[str(off)] = vars(accuracy(n, h))
    stats = vars(accuracy(rows[0]["samples"], rows[0]["hits"])) if rows else vars(accuracy(0, 0))
    ties, missing = db.execute(
        """SELECT count(CASE WHEN settle=entry THEN 1 END),
        count(CASE WHEN settle IS NULL AND start+601<=? THEN 1 END) FROM interval_calls""",
        (now,),
    ).fetchone()
    first = db.execute("SELECT first_slot FROM interval_epoch WHERE id=1").fetchone()[0]
    expected = sum(max(0, (int(now)-1-off)//DURATION - (first-1-off)//DURATION) for off in OFFSETS)
    recorded = db.execute("SELECT count(*) FROM interval_calls WHERE start>=? AND start<=?", (first,now-1)).fetchone()[0]
    return dict(**stats, groups=groups, rows=rows, ties=ties, missing=missing, skipped=max(0,expected-recorded))
