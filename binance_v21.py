"""Prospective BTC reversal challenger. Public data only, no wallet or orders."""

from __future__ import annotations

import json
from pathlib import Path

from . import binance_intervals as slots, binance_reversal as rev
from .binance_wave import MAX_AGE
from .signals import accuracy

VERSION = "v21-reversal-1"
MIN_SAMPLES = 200
MIN_LOWER = 0.60


def classify(snapshot, side):
    """Preserve all existing bar checks. Require acceleration or a full turn."""
    key, reason = rev.classify(snapshot, side)
    if reason:
        return key, reason
    sign = 1 if side == "up" else -1
    r = snapshot["reversal"]
    slow = (snapshot.get("direction_inputs") or {}).get("slow")
    unanimous = all(sign * r[k] > 0 for k in ("ema_turn", "kdj_turn", "macd_turn"))
    if slow is None or not (
        sign * (r["flow"] - slow) > 0 or (unanimous and sign * snapshot.get("bar", 0) > 0)
    ):
        return key, "acceleration"
    return key, None


def estimate(groups, key):
    """Disjoint parent prior. Never count the target group's own wins twice."""
    h, n = groups.get(key, (0, 0))
    if n < rev.MIN_OBSERVATIONS or not 0 <= h <= n:
        return None, None
    successes = total = 0
    for name, (a, b) in groups.items():
        if name != key and name.endswith(":3") and not name.startswith("narrow:") and 0 <= a <= b:
            successes += a
            total += b
    weight = min(40, total)
    prior = (successes + 10) / (total + 20)
    p = (h + 10 + weight * prior) / (n + 20 + weight)
    return p, (1 + rev.PAYOUT) * p - 1 - rev.COST


def metrics(outcomes):
    """Chronological returns, one unit per resolved, non-tie simulation."""
    n = h = equity = peak = drawdown = 0
    for hit in outcomes:
        if hit is None:
            continue
        n += 1
        h += int(hit)
        equity += (rev.PAYOUT if hit else -1) - rev.COST
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return dict(
        vars(accuracy(n, h)),
        net=round(equity, 6),
        loss=round((n - h) * (1 + rev.COST), 6),
        drawdown=round(drawdown, 6),
        stress=round(equity - n * rev.COST, 6),
    )


def compare(base, trial):
    return {
        "both": bool(base["samples"] and trial["samples"]),
        "accuracy": bool(base["samples"] and trial["samples"] and trial["accuracy"] > base["accuracy"]),
        "net": trial["net"] >= base["net"] and trial["stress"] > 0,
        "loss": trial["loss"] <= base["loss"],
        "drawdown": trial["drawdown"] <= base["drawdown"],
    }


ROOT = Path(__file__).parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS v21_checks(
 start INTEGER PRIMARY KEY CHECK(start%450=0), version TEXT NOT NULL,
 checked REAL NOT NULL CHECK(checked>=start-60 AND checked<start-57),
 book_at REAL NOT NULL CHECK(book_at<=checked AND book_at>checked-6),
 bid REAL NOT NULL, reference REAL NOT NULL, anchor REAL NOT NULL, side TEXT,
 cohort TEXT, probability REAL, samples INTEGER NOT NULL, ev REAL, reason TEXT,
 final_at REAL CHECK(final_at>=start-6 AND final_at<start),
 final_book REAL CHECK(final_book>=start-6 AND final_book<=final_at),
 final_bid REAL, final_index REAL, books INTEGER, support INTEGER, final_reason TEXT,
 entered INTEGER NOT NULL DEFAULT 0, entry REAL, entry_at REAL, settle REAL, settle_at REAL,
 CHECK(entered=0 OR (side IS NOT NULL AND entry IS NOT NULL AND final_at IS NOT NULL
   AND final_book IS NOT NULL AND reason IS NULL AND final_reason IS NULL
   AND books>=3 AND support>=2 AND ev>0)),
 CHECK(entry_at>=start AND entry_at<start+1),
 CHECK(settle_at>=start+600 AND settle_at<start+601)
);
CREATE TABLE IF NOT EXISTS v21_risk(
 id INTEGER PRIMARY KEY CHECK(id=1), settled REAL NOT NULL, streak INTEGER NOT NULL,
 paused INTEGER NOT NULL, left_zone INTEGER NOT NULL, asof REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS v21_verdict(
 version TEXT PRIMARY KEY, cutoff INTEGER NOT NULL, passed INTEGER NOT NULL, summary TEXT NOT NULL
);
"""


def load_prior(now):
    try:
        p = json.loads((ROOT / "binance_v21.json").read_text())
        if (
            p["version"] == VERSION
            and 0 < p["until"] <= now
            and all(type(h) is int and type(n) is int and 0 <= h <= n for h, n in p["groups"].values())
        ):
            return p["groups"]
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return {}


def history_passed():
    """No switch on stale, absent, empty or failed historical evidence."""
    try:
        for name, first, stop in (("audit", 2023, 2025), ("replication", 2021, 2022)):
            doc = json.loads((ROOT / "output" / f"Binance-V21-{name}.json").read_text())
            summary = doc["expanding"]
            if (
                doc["version"] != VERSION
                or (doc["first"], doc["stop"]) != (first, stop)
                or doc["embargo"] < 600
                or summary["passed"] is not True
                or not all(compare(summary["base"], summary["candidate"]).values())
                or len(summary["folds"]) != 4 * (stop - first)
                or sum(f["candidate"]["net"] > 0 for f in summary["folds"]) < 2
            ):
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def plan(f, side, risk, groups):
    """Frozen prior. Rejected candidates get labels, never feed the ongoing test."""
    d = dict(
        side=rev.extreme(f.get("loc")), reason="location", probability=None, ev=None, samples=0, cohort=None
    )
    if not d["side"] or not f.get("reversal") or not f.get("direction_inputs"):
        return d
    key, reason = classify(f, d["side"])
    if not reason:
        prob, ev = estimate(groups, key)
        d.update(probability=prob, ev=ev, samples=groups.get(key, (0, 0))[1])
        if risk["paused"]:
            reason = "paused"
        elif not rev.pressure(f, d["side"]):
            reason = "book"
        elif ev is None:
            reason = "samples"
        elif ev <= 0:
            reason = "ev"
        elif side != d["side"]:
            reason = "eligibility"
    return dict(d, reason=reason, cohort=key)


def allowed(db, t, side):
    left, right = slots.day_bounds(t)
    rows = db.execute(
        """SELECT start,side FROM v21_checks WHERE entered=1 AND version=?
                       AND start>=? AND start<? ORDER BY start DESC""",
        (VERSION, min(left, t - 600), min(t, right)),
    ).fetchall()
    return sum(at >= left for at, _ in rows) < slots.DAILY_ENTRY_CAP and not any(
        at + 600 > t and last != side for at, last in rows
    )


def preview(db, t, now, f, index, side, risk, groups):
    if (
        not f.get("fresh")
        or not f.get("depth")
        or not f.get("direction_inputs")
        or not f.get("reversal")
        or not t - 60 <= now < t - 57
        or f.get("asof") != int(now) // 60 * 60
        or not all(now - MAX_AGE < f.get(k, 0) <= now for k in ("at", "book_at"))
    ):
        return None
    d = plan(f, side, risk, groups)
    if not d["reason"] and not allowed(db, t, side):
        d["reason"] = "risk"
    db.execute(
        """INSERT INTO v21_checks
              (start,version,checked,book_at,bid,reference,anchor,side,cohort,probability,samples,ev,reason)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(start) DO NOTHING""",
        (
            t,
            VERSION,
            now,
            f["book_at"],
            f["depth"]["buy"],
            f["direction_inputs"]["close"],
            index,
            d["side"],
            d["cohort"],
            d["probability"],
            d["samples"],
            d["ev"],
            d["reason"],
        ),
    )
    return get_preview(db, t)


def get_preview(db, t):
    row = db.execute("SELECT * FROM v21_checks WHERE start=? AND version=?", (t, VERSION)).fetchone()
    return dict(row) if row else None


def final(t, now, f, tick, side, risk, setup):
    """Called before the boundary. Distinct exchange update IDs, never repeated polls."""
    if (
        not setup
        or setup["start"] != t
        or setup["version"] != VERSION
        or not t - 60 <= setup["checked"] < t - 57
    ):
        return None
    if (
        not t - MAX_AGE <= now < t
        or not f.get("fresh")
        or f.get("asof") != (t - 1) // 60 * 60
        or not tick
        or not all(t - MAX_AGE <= x <= now for x in (tick[0], f.get("book_at", 0), f.get("at", 0)))
    ):
        return None
    depth = f.get("depth") or {}
    if not depth or not f.get("reversal") or not f.get("direction_inputs"):
        return None
    recent = []
    for at, uid, buy in f.get("book_history", ()):
        if (
            t - MAX_AGE <= at <= now
            and 0 < buy < 1
            and (not recent or (at > recent[-1][0] and uid > recent[-1][1]))
        ):
            recent.append((at, uid, buy))
    direction = setup["side"]
    sign = 1 if direction == "up" else -1
    support = sum(sign * (buy - 0.5) > 0 for _, _, buy in recent[-3:]) if direction else 0
    reason = setup["reason"]
    if not reason:
        if risk["paused"]:
            reason = "paused"
        elif not rev.confirmed(f, side, risk, setup, version=VERSION):
            reason = "recheck"
        elif (
            len(recent) < 3
            or recent[-1][0] != f["book_at"]
            or support < 2
            or recent[-1][2] != depth["buy"]
            or sign * (depth["buy"] - 0.5) <= 0
        ):
            reason = "depth"
        elif sign * (tick[1] - setup["anchor"]) < 0:
            reason = "fallback"
    return dict(
        start=t,
        at=now,
        book=f["book_at"],
        bid=depth["buy"],
        index=tick[1],
        books=len(recent),
        support=support,
        reason=reason,
    )


def mark(db, t, at, price, last, paused):
    """Only the boundary price and risk veto can be added after a decision."""
    if not t <= at < t + 1:
        return
    if t % slots.ENTRY_INTERVAL == 0:
        locked = last if last and last["start"] == t else {}
        reason = locked.get("reason", "missing")
        if not reason and paused:
            reason = "paused"
        db.execute(
            """UPDATE v21_checks SET entry=?,entry_at=?,final_at=?,final_book=?,final_bid=?,
                      final_index=?,books=?,support=?,final_reason=?,entered=?
                      WHERE start=? AND version=? AND entry IS NULL""",
            (
                price,
                at,
                locked.get("at"),
                locked.get("book"),
                locked.get("bid"),
                locked.get("index"),
                locked.get("books"),
                locked.get("support"),
                reason,
                int(reason is None),
                t,
                VERSION,
            ),
        )
    if (t - 600) % slots.ENTRY_INTERVAL == 0:
        db.execute(
            """UPDATE v21_checks SET settle=?,settle_at=? WHERE start=? AND version=?
                      AND entry IS NOT NULL AND settle IS NULL""",
            (price, at, t - 600, VERSION),
        )


def comparison(db, now):
    # Fixed first cohort, no repeated peeking for a favourable stopping time.
    first = db.execute(
        "SELECT min(start) FROM v21_checks WHERE version=? AND checked<=?", (VERSION, now)
    ).fetchone()[0]
    rows = db.execute(
        """SELECT start,(settle>entry)=(side='up') FROM v21_checks
                WHERE version=? AND entered=1 AND entry<>settle AND settle_at<=?
                ORDER BY start LIMIT ?""",
        (VERSION, now, MIN_SAMPLES),
    ).fetchall()
    cutoff = rows[-1][0] if len(rows) == MIN_SAMPLES else int(now) - 600
    base = db.execute(
        """SELECT (settle>entry)=(side='up') FROM interval_calls
              WHERE start BETWEEN ? AND ? AND entry<>settle AND settle_at<=? ORDER BY start""",
        (first, cutoff, now),
    ).fetchall()
    missing = db.execute(
        """SELECT count(*) FROM v21_checks WHERE version=? AND start<=?
                           AND (entry IS NULL OR final_book IS NULL OR settle IS NULL)""",
        (VERSION, min(cutoff, int(now) - 601)),
    ).fetchone()[0]
    missing += db.execute(
        """SELECT count(*) FROM interval_calls WHERE start BETWEEN ? AND ?
                     AND settle IS NULL""",
        (first, min(cutoff, int(now) - 601)),
    ).fetchone()[0]
    # A missing precheck cannot silently exclude a baseline entry.
    missing += db.execute(
        """SELECT count(*) FROM interval_calls c
                          WHERE c.start BETWEEN ? AND ? AND c.settle_at<=?
                            AND NOT EXISTS(SELECT 1 FROM v21_checks t
                                WHERE t.start=c.start AND t.version=?)""",
        (first, cutoff, now, VERSION),
    ).fetchone()[0]
    old = metrics(hit for (hit,) in base)
    new = metrics(hit for _, hit in rows)
    checks = compare(old, new)
    checks.update(
        samples=new["samples"] == MIN_SAMPLES, lower=(new["lower"] or 0) >= MIN_LOWER, data=not missing
    )
    return dict(first=first, cutoff=cutoff, base=old, candidate=new, missing=missing, checks=checks)


def freeze(db, now, history_ok):
    if db.execute("SELECT 1 FROM v21_verdict WHERE version=?", (VERSION,)).fetchone():
        return
    if (
        db.execute(
            """SELECT count(*) FROM v21_checks WHERE version=? AND entered=1
              AND entry<>settle AND settle_at<=?""",
            (VERSION, now),
        ).fetchone()[0]
        < MIN_SAMPLES
    ):
        return
    report = comparison(db, now)
    passed = history_ok and all(report["checks"].values())
    db.execute(
        "INSERT OR IGNORE INTO v21_verdict VALUES(?,?,?,?)",
        (VERSION, report["cutoff"], int(passed), json.dumps(report, allow_nan=False)),
    )


def report(db, now, history_ok):
    fixed = db.execute("SELECT passed,summary FROM v21_verdict WHERE version=?", (VERSION,)).fetchone()
    stats = json.loads(fixed[1]) if fixed else comparison(db, now)
    released = bool(
        fixed
        and fixed[0]
        and history_ok
        and stats["candidate"]["samples"] == MIN_SAMPLES
        and (stats["candidate"]["lower"] or 0) >= MIN_LOWER
        and not stats["missing"]
        and all(compare(stats["base"], stats["candidate"]).values())
        and all(stats["checks"].values())
    )
    latest = db.execute(
        """SELECT start, checked, final_at, final_book, books, support, reason, final_reason,
                         probability, ev, side, entered FROM v21_checks WHERE version=?
                         AND checked<=? ORDER BY start DESC LIMIT 1""",
        (VERSION, now),
    ).fetchone()
    total, aligned, pending = db.execute(
        """SELECT count(*),count(final_book),
              count(CASE WHEN entered=1 AND settle IS NULL THEN 1 END) FROM v21_checks
              WHERE version=? AND checked<=?""",
        (VERSION, now),
    ).fetchone()
    return dict(
        stats,
        version=VERSION,
        history_passed=history_ok,
        required=MIN_SAMPLES,
        active=released,
        completed=bool(fixed),
        total=total,
        aligned=aligned,
        pending=pending,
        latest=dict(latest) if latest else None,
    )
