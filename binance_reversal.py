"""Closed-bar reversal checks and empirical calibration for simulated BTC entries only."""

import json
import math
from pathlib import Path

from .binance_wave import LOW_ZONE, HIGH_ZONE, ema, us_open

MIN_OBSERVATIONS = 20
COST = 0.01  # Stress allowance per unit staked, not an exchange fee quote.
PAYOUT = 0.80
MODEL = Path(__file__).with_name("binance_reversal.json")
VERSION = "reversal-v1"


def features(rows, closes, hist, atr):
    """All arrays end at the same completed minute, never the forming candle."""
    fast, slow = ema(closes, 7), ema(closes, 25)
    k = d = j = 50.0
    for i in range(len(rows) - 36, len(rows)):
        nine = rows[i - 8 : i + 1]
        low, high = min(x[3] for x in nine), max(x[2] for x in nine)
        rsv = 100 * (closes[i] - low) / (high - low) if high > low else 50.0
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
        prev, j = j, 3 * k - 2 * d
    center = sum(closes[-20:]) / 20
    band = 2 * math.sqrt(sum((x - center) ** 2 for x in closes[-20:]) / 20)
    travel = sum(abs(b - a) for a, b in zip(closes[-16:-1], closes[-15:]))
    efficiency = (closes[-1] - closes[-16]) / travel if travel else 0
    if 2 * band <= max(2.5 * atr, center * 0.0008):
        regime = "narrow"
    elif efficiency >= 0.45 and fast[-1] > slow[-1] > slow[-4]:
        regime = "uptrend"
    elif efficiency <= -0.45 and fast[-1] < slow[-1] < slow[-4]:
        regime = "downtrend"
    else:
        regime = "wide"
    quote = rows[-1][6]
    prior = sum(x[6] for x in rows[-21:-1]) / 20
    return dict(
        regime=regime,
        change=closes[-1] - closes[-2],
        ema_turn=fast[-1] - fast[-2],
        kdj_turn=j - prev,
        macd_turn=hist[-1] - hist[-2],
        boll=(closes[-1] - center) / band if band else 0,
        volume=quote / prior if prior else 0,
        flow=2 * rows[-1][7] / quote - 1 if quote else 0,
    )


def extreme(loc):
    if loc is not None:
        if 0 <= loc <= LOW_ZONE:
            return "up"
        if HIGH_ZONE <= loc <= 1:
            return "down"
    return None


def classify(f, side):
    """A single cohort per extreme. No depth is imputed in the minute archive."""
    r = f["reversal"]
    sign = 1 if side == "up" else -1
    turns = sum(sign * r[k] > 0 for k in ("ema_turn", "kdj_turn", "macd_turn"))
    swing = sign * r["change"] > 0 and sign * r["boll"] <= -0.4
    active = r["volume"] >= 0.7 and sign * r["flow"] > 0
    grade = int(swing) + int(active) + int(turns >= 2)
    key = f'{r["regime"]}:{side}:{grade}'
    reason = None
    if r["regime"] == "narrow":
        reason = "narrow"
    elif not swing:
        reason = "price"
    elif not active:
        reason = "flow"
    elif turns < 2 or (r["regime"], side) in {("uptrend", "down"), ("downtrend", "up")} and turns < 3:
        reason = "momentum"
    return key, reason


def estimate(hits, samples):
    if samples < MIN_OBSERVATIONS or not 0 <= hits <= samples:
        return None, None
    # Ten successes and ten failures regularize small cohorts toward neutrality.
    p = (hits + 10) / (samples + 20)
    return p, p * (1 + PAYOUT) - 1 - COST


def load_calibration():
    try:
        model = json.loads(MODEL.read_text())
        rows = model.get("rows")
        rows_ok = rows is None or (
            isinstance(rows, list)
            and all(
                isinstance(row, list)
                and len(row) == 3
                and isinstance(row[0], int)
                and isinstance(row[1], str)
                and row[2] in (0, 1)
                for row in rows
            )
        )
        policy_ok = rows is None or (
            model.get("policy") == "v22-reversal-1"
            and model.get("threshold") == 0.56
            and model.get("window_days") == 365
        )
        if (
            model["version"] == VERSION
            and isinstance(model["until"], int)
            and rows_ok
            and policy_ok
            and all(
                isinstance(h, int) and isinstance(n, int) and 0 <= h <= n for h, n in model["groups"].values()
            )
        ):
            return model
    except (ValueError, OSError, TypeError, AttributeError, KeyError):
        pass
    return dict(until=0, groups={})


SCHEMA = """
CREATE TABLE IF NOT EXISTS interval_risk(
 id INTEGER PRIMARY KEY CHECK(id=1), settled REAL NOT NULL, streak INTEGER NOT NULL,
 paused INTEGER NOT NULL, left_zone INTEGER NOT NULL, asof REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS interval_reversals(
 start INTEGER PRIMARY KEY, version TEXT NOT NULL, checked REAL NOT NULL,
 side TEXT NOT NULL, cohort TEXT NOT NULL, reference REAL NOT NULL, bid_share REAL,
 samples INTEGER NOT NULL, probability REAL, ev REAL, reason TEXT,
 entry REAL, settle REAL, settle_at REAL,
 CHECK(start%450=0 AND checked>=start-60 AND checked<start-57),
 CHECK(settle_at IS NULL OR (settle_at>=start+600 AND settle_at<start+601))
);
"""


def risk_state(db):
    row = db.execute("SELECT * FROM interval_risk WHERE id=1").fetchone()
    return dict(streak=row[2], paused=bool(row[3]), left_zone=bool(row[4]), asof=row[5])


def update_risk(db, now, bar=None, *, trial=False):
    """Consume each scored settlement once. Only later completed bars unlock a pause."""
    # Two separate ledgers, identical stop/rearm state machine.
    table = "v21_risk" if trial else "interval_risk"
    source = "v21_checks WHERE entered=1 AND" if trial else "interval_calls WHERE"
    row = db.execute(f"SELECT * FROM {table} WHERE id=1").fetchone()
    if row:
        _, cursor, streak, paused, left, last = row
    else:
        cursor = streak = paused = left = last = 0
    results = db.execute(
        f"""SELECT settle_at, (settle>entry)=(side='up') FROM {source}
           settle<>entry AND settle_at>? AND settle_at<=? ORDER BY settle_at DESC"""
        + (" LIMIT 3" if not row else ""),
        (cursor, now),
    ).fetchall()
    for at, hit in reversed(results):
        cursor = at
        if paused:
            continue  # An overlapping position cannot clear or extend the latch.
        streak = 0 if hit else streak + 1
        if streak >= 3:
            paused, left, last = 1, 0, at
    if paused and bar:
        asof, loc = bar
        if last < asof <= now and 0 <= now - asof < 66 and 0 <= loc <= 1:
            last = asof
            if LOW_ZONE < loc < HIGH_ZONE:
                left = 1
            elif left:
                streak = paused = left = 0
    state = (1, cursor, streak, paused, left, last)
    if not row or tuple(row) != state:
        db.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?,?,?,?,?)", state)
    return dict(streak=streak, paused=bool(paused), left_zone=bool(left), asof=last)


def history(db, model, now, *, left=0, cutoff=None):
    """Only mature past outcomes. Unselected extreme previews also contribute labels.

    When the prior carries timestamped ``rows`` (the V22 rolling prior), only rows in
    ``[left, cutoff - 600)`` are counted.  The legacy cumulative ``groups`` format is
    kept for old snapshots and tests.  Live labels are merged when they start at or
    after the prior's ``until`` and settled before ``cutoff``.
    """
    cutoff = model["until"] if cutoff is None else cutoff
    if not cutoff or cutoff > now:
        return {}
    rows = model.get("rows")
    if rows is None:
        groups = dict(model["groups"])
    else:
        groups = {}
        for t, key, hit in rows:
            if left <= t and t + 600 < cutoff:
                h, n = groups.get(key, (0, 0))
                groups[key] = [h + hit, n + 1]
    if rows is None:
        for key, hits, n in db.execute(
            """SELECT cohort, sum((settle>entry)=(side='up')),count(*) FROM interval_reversals
               WHERE version=? AND start>=? AND settle_at<? AND entry<>settle GROUP BY cohort""",
            (VERSION, max(model["until"], left), now),
        ):
            h, k = groups.get(key, (0, 0))
            groups[key] = (h + hits, k + n)
    else:
        # V22 live labels must match the audit sample: whole-minute 900s slots,
        # excluding the US-open window.  Live also previews at half-minute 450s
        # slots (for actual entries) and during news/cooldown; those rows are kept
        # for entry audit but must not enter the probability prior.
        for start, key, hit in db.execute(
            """SELECT start,cohort,(settle>entry)=(side='up') FROM interval_reversals
               WHERE version=? AND start>=? AND settle_at<? AND entry<>settle ORDER BY start""",
            (VERSION, max(model["until"], left), now),
        ):
            if start % 900 or us_open(start):
                continue
            h, n = groups.get(key, (0, 0))
            groups[key] = (h + int(hit), n + 1)
    return groups


def pressure(f, side):
    share = f.get("depth", {}).get("buy")
    return share is not None and 0 < share < 1 and (share > 0.5 if side == "up" else share < 0.5)


def evaluate(f, risk, groups, *, threshold=None, window_days=None):
    """Estimate a directional hit probability from *before* the book filter."""
    r = f.get("reversal") or {}
    result = dict(
        **risk,
        regime=r.get("regime"),
        samples=0,
        probability=None,
        ev=None,
        payout=PAYOUT,
        cost=COST,
        threshold=threshold,
        window_days=window_days,
        reason="stale",
        side=None,
    )
    if not f.get("fresh") or not r or not f.get("direction_inputs") or not f.get("depth"):
        return result
    side = extreme(f.get("loc"))
    if not side:
        return dict(result, reason="location")
    key, reason = classify(f, side)
    h, n = groups.get(key, (0, 0))
    p, ev = estimate(h, n)
    if risk["paused"]:
        reason = "paused"
    elif not reason:
        if not pressure(f, side):
            reason = "book"
        elif threshold is not None:
            if p is None:
                reason = "samples"
            elif p < threshold:
                reason = "probability"
        elif ev is None:
            reason = "samples"
        elif ev <= 0:
            reason = "ev"
    return dict(result, side=side, cohort=key, samples=n, probability=p, ev=ev, reason=reason)


def remember(db, start, now, snap, decision, approved):
    if decision["side"] is None:
        return
    db.execute(
        """INSERT OR IGNORE INTO interval_reversals
        (start, version, checked, side, cohort, reference, bid_share, samples, probability, ev, reason)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            start,
            VERSION,
            now,
            decision["side"],
            decision["cohort"],
            snap["direction_inputs"]["close"],
            snap["depth"]["buy"],
            decision["samples"],
            decision["probability"],
            decision["ev"],
            decision["reason"] or (None if approved else "eligibility"),
        ),
    )


def mark(db, start, now, price):
    if start % 450 == 0:
        db.execute("UPDATE interval_reversals SET entry=? WHERE start=? AND entry IS NULL", (price, start))
    if (start - 600) % 450 == 0:
        db.execute(
            """UPDATE interval_reversals SET settle=?,settle_at=?
                    WHERE start=? AND settle_at IS NULL AND entry IS NOT NULL""",
            (price, now, start - 600),
        )


def confirmed(f, side, risk, setup, *, version=VERSION, threshold=None):
    # The probability is frozen at T-60. Do not demand two consecutive reversals,
    # or reuse a pre-upgrade preview that lacks the supporting observation.
    if (
        not setup
        or risk["paused"]
        or not side
        or not f.get("fresh")
        or setup["side"] != side
        or setup["version"] != version
        or setup["reason"]
        or (threshold is None and (not setup["ev"] or setup["ev"] <= 0))
        or (
            threshold is not None
            and (setup["probability"] is None or setup["probability"] < threshold)
        )
        or not pressure(f, side)
        or extreme(f.get("loc")) != side
    ):
        return False
    r = f.get("reversal") or {}
    sign = 1 if side == "up" else -1
    last = (f.get("direction_inputs") or {}).get("close")
    return bool(
        last
        and r
        and r["regime"] != "narrow"
        and sign * (last - setup["reference"]) >= 0
        and sign * r["flow"] > 0
        and (sign * r["kdj_turn"] > 0 or sign * r["macd_turn"] > 0)
    )
