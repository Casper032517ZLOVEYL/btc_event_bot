"""Independent forward-only BTC index forecasts. No wallet or orders."""

from .signals import accuracy
from .binance_direction import VERSION
from .binance_wave import HIGH_ZONE, LOW_ZONE

DURATION = 600
ENTRY_INTERVAL = 450
NOTICE = 60
DAILY_ENTRY_CAP = 25
OFFSETS = (0, 210, 420)
# First V22 monitor slot (2026-12-27 12:00 Asia/Shanghai). Entries before this
# belong to the legacy pre-V22 rule and must not be presented as V22 results.
V22_LIVE_FROM = 1798344000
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
CREATE TABLE IF NOT EXISTS interval_previews(
    start INTEGER PRIMARY KEY CHECK(start%450=0),
    checked REAL NOT NULL CHECK(checked>=start-60 AND checked<start-57),
    side TEXT CHECK(side IN ('up','down')),
    method TEXT
);
CREATE TABLE IF NOT EXISTS interval_predictions(
    start INTEGER PRIMARY KEY CHECK(start%600 IN (0,210,420)),
    captured REAL NOT NULL CHECK(captured < start AND captured >= start-6),
    side TEXT NOT NULL CHECK(side IN ('up','down')),
    method TEXT NOT NULL,
    model_up REAL CHECK(model_up BETWEEN 0 AND 1),
    candidate_up REAL CHECK(candidate_up BETWEEN 0 AND 1),
    version TEXT NOT NULL,
    location REAL CHECK(location BETWEEN 0 AND 1),
    filter_reason TEXT CHECK(filter_reason IN ('location','stale')),
    entry REAL NOT NULL,
    entry_at REAL NOT NULL CHECK(entry_at>=start AND entry_at<start+1),
    settle REAL,
    settle_at REAL CHECK(settle_at IS NULL OR (settle_at>=start+600 AND settle_at<start+601))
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


def research(snapshot, model_up, candidate_up, price, reference):
    """Unfiltered research, strictly separate from the simulated entries."""
    for p, method in ((candidate_up, "spot_index"), (model_up, "index")):
        if p is not None and p != 0.5:
            return ("up" if p > 0.5 else "down"), method
    bias = snapshot.get("raw_bias", snapshot.get("bias"))
    if bias:
        return ("up" if bias > 0 else "down"), "votes"
    if reference and price != reference:
        return ("up" if price > reference else "down"), "momentum"
    return None, None


def next_entry(at):
    return (int(at)//ENTRY_INTERVAL + 1)*ENTRY_INTERVAL


def next_capture(at):
    return min(next_slot(at), next_entry(at))


def day_bounds(at):
    """Beijing-day bounds for an entry start (UTC+8, no DST)."""
    shift = 8 * 3600
    start = ((int(at) + shift) // 86400) * 86400 - shift
    return start, start + 86400


def daily_entries(db, at):
    start, end = day_bounds(at)
    return db.execute(
        "SELECT count(*) FROM interval_calls WHERE start>=? AND start<?", (start, end)
    ).fetchone()[0]


def daily_cap_reached(db, at, cap=DAILY_ENTRY_CAP):
    return daily_entries(db, at) >= cap


def eligible(snapshot, model_side, price, reference, start, cooldown_until):
    from .binance_wave import us_open
    if (not snapshot.get("fresh") or snapshot.get("reason") in
            {"stale", "news", "news_unknown", "us_open", "cooldown"} or
            cooldown_until > start or us_open(start)):
        return None, None
    return forecast(snapshot, model_side, price, reference)


def reversal_blocked(db, side, start):
    """Skip an opposite-direction entry while the previous contract is live.

    The next 7.5-minute slot is a fresh evaluation; if the prior contract has
    expired by then, a reversal is allowed. This avoids stacking a chase in the
    opposite direction during the last 2.5 minutes of an open contract.
    """
    row = db.execute(
        "SELECT side,start FROM interval_calls WHERE start<? ORDER BY start DESC LIMIT 1",
        (start,),
    ).fetchone()
    return bool(row and row[0] != side and row[1] + DURATION > start)


def timeline(entries, predictions):
    """Compatibility view for older clients. New clients read both ledgers directly."""
    rows = {}
    for prediction in predictions:
        row = dict(prediction)
        row.update(
            kind="prediction", entry_status="仅预测", has_prediction=True,
            prediction_side=prediction.get("side"),
            prediction_method=prediction.get("method"),
            prediction_accuracy=prediction.get("accuracy"),
            prediction_hit=prediction.get("hit"),
            entry_side=None, entry_method=None, entry_accuracy=None,
        )
        rows[row["start"]] = row
    for entry in entries:
        start = entry["start"]
        if start in rows:
            row = rows[start]
            row.update(
                kind="entry", entry_status="符合入场", side=entry["side"],
                method=entry["method"], entry=entry["entry"], entry_at=entry["entry_at"],
                settle=entry["settle"], settle_at=entry["settle_at"], actual=entry["actual"],
                hit=entry["hit"], accuracy=entry["accuracy"], samples=entry["samples"],
                hits=entry["hits"], caution=entry["caution"],
                entry_side=entry["side"], entry_method=entry["method"],
                entry_accuracy=entry["accuracy"],
            )
        else:
            row = dict(entry)
            row.update(
                kind="entry", entry_status="符合入场", has_prediction=False,
                prediction_side=None, prediction_method=None, prediction_accuracy=None,
                prediction_hit=None, entry_side=entry["side"], entry_method=entry["method"],
                entry_accuracy=entry["accuracy"],
            )
            rows[start] = row
    return sorted(rows.values(), key=lambda row: row["start"], reverse=True)


def freeze_preview(db, start, checked, side, method):
    # The notice is immutable across duplicate feed updates and restarts.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM interval_calls WHERE start>? LIMIT 1",
                  (start-ENTRY_INTERVAL,)).fetchone():
        side = method = None
    db.execute("INSERT OR IGNORE INTO interval_previews VALUES(?,?,?,?)",
               (start,checked,side,method))
    return tuple(db.execute("SELECT start,checked,side,method FROM interval_previews WHERE start=?",
                            (start,)).fetchone())


def settle(db, at, price):
    # Entries and expiries use different clocks (450s vs 600s).
    start=int(at)-DURATION
    for table in ("interval_calls","interval_predictions"):
        db.execute(f"UPDATE {table} SET settle=?,settle_at=? WHERE start=? AND settle IS NULL",
                   (price,at,start))


def record(db, start, at, price, pending, observation=None):
    settle(db,at,price)
    if pending and pending[0]==start and start%ENTRY_INTERVAL==0:
        db.execute(
            """INSERT OR IGNORE INTO interval_calls
            (start,captured,side,method,votes,caution,entry,entry_at)
            SELECT ?,?,?,?,?,?,?,?
            WHERE EXISTS(SELECT 1 FROM interval_previews WHERE start=? AND side=?)
              AND NOT EXISTS(SELECT 1 FROM interval_calls WHERE start>?)""",
            (*pending,price,at,start,pending[2],start-ENTRY_INTERVAL),
        )
    if observation and observation[0] == start:
        db.execute(
            """INSERT OR IGNORE INTO interval_predictions
               (start,captured,side,method,model_up,candidate_up,version,location,filter_reason,entry,entry_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (*observation, price, at),
        )


def _stats(db, now, *, predictions=False):
    table = "interval_predictions" if predictions else "interval_calls"
    rows = db.execute(
        f"""
        WITH scored AS (
          SELECT *, start+600 AS end, start%600 AS offset,
            CASE WHEN settle>entry THEN 'up' WHEN settle<entry THEN 'down'
                 WHEN settle=entry THEN 'tie' END AS actual,
            CASE WHEN settle<>entry THEN (settle>entry)=(side='up') END AS hit
          FROM {table}
        )
        SELECT *, count(hit) OVER (ORDER BY start) AS samples,
                  coalesce(sum(hit) OVER (ORDER BY start),0) AS hits
        FROM scored ORDER BY start DESC"""
    ).fetchall()
    rows = [dict(r) for r in rows]
    for r in rows:
        r["accuracy"] = r["hits"] / r["samples"] if r["samples"] else None
    groups = {}
    for off, n, h in db.execute(
        f"""SELECT start%600,count(*),sum((settle>entry)=(side='up'))
          FROM {table} WHERE settle<>entry GROUP BY start%600"""
    ):
        groups[str(off)] = vars(accuracy(n, h))
    stats = vars(accuracy(rows[0]["samples"], rows[0]["hits"])) if rows else vars(accuracy(0, 0))
    ties, missing = db.execute(
        f"""SELECT count(CASE WHEN settle=entry THEN 1 END),
        count(CASE WHEN settle IS NULL AND start+601<=? THEN 1 END) FROM {table}""",
        (now,),
    ).fetchone()
    return dict(**stats, groups=groups, rows=rows, ties=ties, missing=missing)


def _summary(rows):
    """Compact simulated ledger for the V22 live/legacy split."""
    ordered = sorted((r for r in rows if r.get("hit") is not None), key=lambda r: r["start"])
    n = len(ordered)
    hits = sum(int(r["hit"]) for r in ordered)
    equity = peak = drawdown = loss = 0.0
    for r in ordered:
        if r["hit"]:
            equity += 0.80 - 0.01
        else:
            equity += -1.0 - 0.01
            loss += 1.01
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    a = vars(accuracy(n, hits))
    return dict(
        **a,
        net=round(equity, 6),
        loss=round(loss, 6),
        drawdown=round(drawdown, 6),
        stress=round(equity - n * 0.01, 6),
    )


def _expected(first, stop):
    # Only count boundaries whose whole first second has elapsed.
    return sum(max(0, (int(stop) - 1 - off) // DURATION - (first - 1 - off) // DURATION) for off in OFFSETS)


def review(db, now):
    first, since = (
        db.execute("SELECT first_slot FROM interval_epoch WHERE id=?", (i,)).fetchone()[0] for i in (1, 2)
    )
    selected = _stats(db, now)
    live_rows = [r for r in selected["rows"] if r["start"] >= V22_LIVE_FROM]
    legacy_rows = [r for r in selected["rows"] if r["start"] < V22_LIVE_FROM]
    all_slots = _stats(db, now, predictions=True)
    legacy_end = min(now, since)
    legacy = db.execute(
        "SELECT count(*) FROM interval_calls WHERE start>=? AND start<=?", (first, legacy_end - 1)
    ).fetchone()[0]
    count, filtered, stale = db.execute(
        """SELECT count(*),count(CASE WHEN filter_reason='location' THEN 1 END),
                 count(CASE WHEN filter_reason='stale' THEN 1 END)
           FROM interval_predictions WHERE start>=? AND start<=?""",
        (since, now - 1),
    ).fetchone()
    absent = max(0, _expected(since, now) - count)
    all_slots.update(since=since, skipped=absent, filtered=filtered, stale=stale)
    # Both forecasts must exist at the same boundary. Never compare different samples.
    by_offset = {}
    for off, n, h0, h1, b0, b1 in db.execute(
        """SELECT start%600, count(*),sum((settle>entry)=(model_up>0.5)),
                 sum((settle>entry)=(candidate_up>0.5)),
                 sum((model_up-(settle>entry))*(model_up-(settle>entry))),
                 sum((candidate_up-(settle>entry))*(candidate_up-(settle>entry)))
           FROM interval_predictions WHERE version=? AND settle<>entry
             AND candidate_up<>0.5 AND model_up<>0.5 GROUP BY start%600""",
        (VERSION,),
    ):
        by_offset[str(off)] = dict(
            samples=n,
            baseline=vars(accuracy(n, h0)),
            candidate=vars(accuracy(n, h1)),
            baseline_error=b0,
            candidate_error=b1,
        )
    n = sum(g["samples"] for g in by_offset.values())

    def combined(name):
        hits = sum(g[name]["hits"] for g in by_offset.values())
        error = sum(g[name + "_error"] for g in by_offset.values())
        return dict(**vars(accuracy(n, hits)), brier=error / n if n else None)

    all_slots["paired"] = dict(
        version=VERSION,
        samples=n,
        baseline=combined("baseline"),
        candidate=combined("candidate"),
        groups=by_offset,
    )
    missed_entries = db.execute(
        """SELECT count(*) FROM interval_previews p WHERE p.side IS NOT NULL AND p.start+1<=?
           AND NOT EXISTS (SELECT 1 FROM interval_calls c WHERE c.start=p.start)""",(now,)
    ).fetchone()[0]
    merged = timeline(selected["rows"], all_slots["rows"])
    return dict(
        **selected,
        unconfirmed=missed_entries,
        live=_summary(live_rows),
        legacy=_summary(legacy_rows),
        live_from=V22_LIVE_FROM,
        entry_interval=ENTRY_INTERVAL,
        daily_entries=daily_entries(db, now),
        daily_cap=DAILY_ENTRY_CAP,
        predictions=all_slots,
        timeline=merged,
        skipped=absent + stale,
        filtered=filtered,
        legacy_unknown=max(0, _expected(first, legacy_end) - legacy),
    )
