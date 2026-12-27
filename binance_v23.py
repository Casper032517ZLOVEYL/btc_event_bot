"""BTC 10m reversal candidate. Shares V22 market/risk checks. No exchange writes."""

from __future__ import annotations

from . import binance_reversal as rev, binance_v22 as v22

VERSION = "v23-recovery-1"
MIN_PROBABILITY = (1 + 2 * rev.COST) / (1 + rev.PAYOUT)


def classify(f, side):
    """Rejection recovery is an additional route in wide ranges only."""
    key, reason = rev.classify(f, side)
    if reason is None:
        return key + ":turn", None
    r = f["reversal"]
    if reason != "price" or r["regime"] != "wide":
        return None, reason
    sign = 1 if side == "up" else -1
    position = f.get("bar_position")
    atr = f.get("atr")
    if (
        position is None
        or not 0 <= position <= 1
        or not atr
        or atr <= 0
        or sign * (position - 0.5) < 0
        or sign * r["change"] < -0.25 * atr
        or sign * r["boll"] > -0.4
    ):
        return None, reason
    if r["volume"] < 1 or sign * r["flow"] <= 0:
        return None, "flow"
    if sign * r["kdj_turn"] <= 0 or sign * r["macd_turn"] <= 0:
        return None, "momentum"
    return f"wide:{side}:wick", None


def estimate(groups, key):
    h, n = groups.get(key, (0, 0))
    p, ev = rev.estimate(h, n)
    if p is None:
        return None, None, "samples"
    # For the frozen 0.80/0.02 assumptions a strict boundary is essential.
    accepted = p >= v22.THRESHOLD and p > MIN_PROBABILITY
    return p, ev, None if accepted else "stress"


# V23 failed the historical gates. Capture probabilities for diagnostics only.
# No entry/settlement writes, risk state, alert hooks or promotion path here.
SCHEMA = """
CREATE TABLE IF NOT EXISTS v23_observations(
 start INTEGER PRIMARY KEY CHECK(start%450=0), version TEXT NOT NULL,
 checked REAL NOT NULL CHECK(checked>=start-60 AND checked<start-57),
 book_at REAL NOT NULL CHECK(book_at<=checked AND book_at>checked-6),
 side TEXT CHECK(side IN ('up','down')), cohort TEXT, samples INTEGER NOT NULL,
 probability REAL CHECK(probability BETWEEN 0 AND 1), reason TEXT, baseline REAL,
 CHECK(probability IS NULL OR (side IS NOT NULL AND cohort IS NOT NULL AND samples>=20))
);
"""
# The first clean hour after V22 was switched to quarter-frozen priors.
MONITOR_FROM = 1798344000  # 2026-12-27 12:00 Asia/Shanghai


def load_files():
    """Failure to read research artifacts must not disable the original strategy."""
    from pathlib import Path
    import json

    root = Path(__file__).parent
    prior = recent = None
    try:
        raw = json.loads((root / "binance_v23.json").read_text())
        if (
            raw["version"] == VERSION
            and raw["cutoff"] == raw["quarter"] - v22.EMBARGO
            and raw["groups"]
            and all(type(h) is int and type(n) is int and 0 <= h <= n for h, n in raw["groups"].values())
        ):
            prior = raw
    except (OSError, KeyError, AttributeError, TypeError, ValueError):
        pass
    try:
        report = json.loads((root / "output/Binance-V23-audit.json").read_text())
        if report["version"] == VERSION:
            segment = report["periods"]["recent"]
            recent = dict(
                baseline=segment["v22"],
                candidate=segment["v23"],
                confirmed=segment["details"]["confirmed"],
                passed=report["passed"],
            )
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return prior, recent


def observe(db, t, now, f, base, prior):
    """Store the first pre-filter score, including rejections. Never re-score at expiry."""
    if (
        not t - 60 <= now < t - 57
        or not f.get("fresh")
        or not f.get("reversal")
        or not f.get("depth")
        or not f.get("direction_inputs")
        or f.get("asof") != int(now) // 60 * 60
        or not all(now - 6 < f.get(k, 0) <= now for k in ("at", "book_at"))
    ):
        return
    side = rev.extreme(f.get("loc"))
    key, why = classify(f, side) if side else (None, "location")
    p = compare = None
    n = 0
    if key:
        if not prior or prior["quarter"] != v22.quarter_start(t):
            why = "expired"
        else:
            n = prior["groups"].get(key, (0, 0))[1]
            p, _, why = estimate(prior["groups"], key)
            # Paired Brier only for the shared bar confirmations, before live vetoes.
            if key.endswith(":turn") and base["side"] == side:
                compare = base["probability"]
    db.execute(
        """INSERT INTO v23_observations
           (start,version,checked,book_at,side,cohort,samples,probability,reason,baseline)
           VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(start) DO NOTHING""",
        (t, VERSION, now, f["book_at"], side, key, n, p, why, compare),
    )


def diagnostics(db, now):
    """One outcome per finished 450s slot, never count a data gap as a strategy skip."""
    from collections import Counter
    from . import binance_intervals as slots

    step = slots.ENTRY_INTERVAL
    last = (int(now) - 1) // step * step
    first = max(MONITOR_FROM, last - (86400 // step - 1) * step)
    expected = max(0, (last - first) // step + 1)
    counts = Counter()
    hits = []
    for at, side, reason, entered, win in db.execute(
        """SELECT p.start,p.side,r.reason,c.start,
                  CASE WHEN c.settle_at<=? AND c.entry<>c.settle
                  THEN (c.settle>c.entry)=(c.side='up') END
           FROM interval_previews p
           LEFT JOIN interval_reversals r ON r.start=p.start AND r.checked=p.checked
           LEFT JOIN interval_calls c ON c.start=p.start
           WHERE p.start BETWEEN ? AND ? ORDER BY p.start""",
        (now, first, last),
    ):
        if entered is not None:
            counts["entered"] += 1
            if win is not None:
                hits.append(win)
        elif side:
            counts["unfilled"] += 1
        elif reason in ("price", "flow", "momentum", "narrow"):
            counts["confirmation"] += 1
        elif reason in ("probability", "samples", "ev"):
            counts["calibration"] += 1
        elif reason:
            counts["other"] += 1
        else:
            counts["outside"] += 1
    observed = sum(counts.values())
    keys = ("entered", "unfilled", "confirmation", "calibration", "other", "outside")
    return dict(
        first=first,
        last=last,
        expected=expected,
        observed=observed,
        missed=expected - observed,
        results=v22.metrics(hits),
        **{k: counts[k] for k in keys},
    )


def scores(db, now):
    """Reuse only raw aligned index opens from the independent capture ledger."""
    from . import binance_v21 as raw

    seen = confirmed = paired = 0
    start = None
    sums = [0.0, 0.0]
    for t, key, p, previous, y in db.execute(
        """SELECT o.start,o.cohort,o.probability,o.baseline,
                  CASE WHEN a.settle_at<=? AND a.entry<>a.settle
                  THEN (a.settle>a.entry)=(o.side='up') END
           FROM v23_observations o
           LEFT JOIN v21_checks a ON a.start=o.start AND a.checked=o.checked
             AND a.book_at=o.book_at AND a.version=? AND a.side=o.side
             AND a.entry_at>=o.start AND a.entry_at<o.start+1
             AND a.settle_at>=o.start+600 AND a.settle_at<o.start+601
           WHERE o.version=? AND o.checked<=? ORDER BY o.start""",
        (now, raw.VERSION, VERSION, now),
    ):
        seen += 1
        start = start or t
        confirmed += int(key is not None)
        if y is not None and p is not None and previous is not None:
            paired += 1
            sums[0] += (y - previous) ** 2
            sums[1] += (y - p) ** 2
    return dict(
        start=start,
        seen=seen,
        confirmed=confirmed,
        paired=paired,
        brier=[round(s / paired, 6) for s in sums] if paired else None,
    )
