"""Frozen V22 reversal candidate, probability filters and comparison metrics.

Simulation/research only: no wallet, no orders, no network calls.

Development used Binance BTCUSDT 1m spot/index archives for 2020-2024 (already seen by
V21) and 2018 labels for training only. 2019 is the unseen test.  Because Binance
futures index archives start in 2020-01, 2019 settles on BTCUSDT spot opens as an
explicit approximation; no index series is fabricated.  Live depth, the T-6s book
recheck, cooldown and the loss-streak pause cannot be exercised by minute archives and
are deliberately left unchanged in the live system, not simulated here.

Production wiring note: live uses ``binance_reversal.history/evaluate/confirmed``
with ``live_groups`` (calendar-quarter-frozen 365-day prior) and the existing
``interval_calls``/``interval_reversals`` ledgers.  The ``v22_checks``/``v22_risk``
lifecycle (``preview``/``final``/``mark``/``allowed``/``update_risk``) below is a
tested research reference, not wired into production.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

from . import binance_reversal as rev
from . import binance_v21 as v21
from .signals import accuracy

VERSION = "v22-reversal-1"
PAYOUT = rev.PAYOUT
COST = rev.COST
BREAKEVEN = (1 + COST) / (1 + PAYOUT)  # 0.56111... net expected value > 0
ROLLING_DAYS = 365
PRIMARY = "v22_primary"
MIN_SAMPLES = rev.MIN_OBSERVATIONS  # 20 outcomes before a cohort is usable
THRESHOLD = 0.56  # primary p threshold; see protocol before changing
EMBARGO = 1800  # labels must mature at least this long before entry start

# Signed, price-normalised, causal model inputs from the closed snapshot at T-60.
MODEL_FEATURES = (
    "slow",
    "fast",
    "accel",
    "atr_pct",
    "expansion",
    "ext",
    "zone_depth",
    "change_atr",
    "bar_atr",
    "ema_atr",
    "kdj_atr",
    "macd_turn_atr",
    "boll_adv",
    "logvol",
    "logact",
    "rsi6",
    "rsi14",
    "trend",
    "sign",
)

# Frozen comparison arms. ``window`` is the training lookback in days (0 = expanding);
# ``threshold`` None means require EV > 0, otherwise require p >= threshold.
# Acceleration, when true, keeps the V21 classify gate and builds history from
# acceleration-passing observations only (as V21 did).
ARMS = {
    "original": dict(acceleration=False, method="legacy", threshold=None, window=0, ev=True),
    "v21": dict(acceleration=True, method="v21", threshold=None, window=0, ev=True),
    "v22_primary": dict(acceleration=False, method="legacy", threshold=THRESHOLD, window=ROLLING_DAYS, ev=False),
    "v22_roll365_p55": dict(acceleration=False, method="legacy", threshold=0.55, window=365, ev=False),
    "v22_expand_p55": dict(acceleration=False, method="legacy", threshold=0.55, window=0, ev=False),
    "v22_accel_legacy": dict(acceleration=True, method="legacy", threshold=None, window=0, ev=True),
    "v22_eb16_p57": dict(acceleration=False, method="eb16", threshold=0.57, window=0, ev=False),
    "v22_confirmed": dict(acceleration=False, method="confirmed", threshold=None, window=0, ev=False),
    "v22_logit": dict(acceleration=False, method="model:logit", threshold=None, window=0, ev=False),
    "v22_hgb": dict(acceleration=False, method="model:hgb", threshold=None, window=0, ev=False),
}

# Arms whose score is fitted by the walk-forward validator rather than a group table.
MODEL_ARMS = tuple(arm for arm, spec in ARMS.items() if spec["method"].startswith("model:"))
MODEL_KINDS = {arm: ARMS[arm]["method"].split(":", 1)[1] for arm in MODEL_ARMS}


def features(f, side):
    """Signed features available at T-60, before any depth or outcome is known.

    ``f`` is ``binance_wave.indicators(rows)`` over 240 completed spot minutes ending at
    T-60.  Signs are oriented to the reversal direction so up/down share one model.
    """
    r, d = f["reversal"], f["direction_inputs"]
    s = 1 if side == "up" else -1
    atr = max(f["atr"], 1e-9)
    price = max(d["close"], 1e-9)
    loc = f["loc"]
    values = dict(
        slow=s * d["slow"],
        fast=s * d["fast"],
        accel=s * (r["flow"] - d["slow"]),
        atr_pct=atr / price * 1000.0,
        expansion=f["expansion"] if f["expansion"] is not None else -1.0,
        ext=loc if s > 0 else 1.0 - loc,
        zone_depth=abs(loc - 0.5),
        change_atr=s * r["change"] / atr,
        bar_atr=s * f["bar"] / atr,
        ema_atr=s * r["ema_turn"] / atr,
        kdj_atr=s * r["kdj_turn"] / atr,
        macd_turn_atr=s * r["macd_turn"] / atr,
        boll_adv=-s * r["boll"],
        logvol=math.log(max(r["volume"], 1e-9)),
        logact=math.log(max(d["activity"], 1e-9)),
        rsi6=s * (f["rsi6"] - 50.0) / 50.0,
        rsi14=s * (f["rsi14"] - 50.0) / 50.0,
        trend=s * f["wave"]["trend"],
        sign=s,
    )
    return [float(values[k]) for k in MODEL_FEATURES]


def estimate(groups, key, method="legacy"):
    """Return (probability, samples).  ``groups`` maps cohort -> [hits, samples].

    legacy : original same-cohort estimator, (h+10)/(n+20), needs n >= 20.
    v21    : V21 disjoint parent-prior estimator (kept only as the baseline arm).
    eb16   : empirical Bayes toward the global checked rate, alpha=16, n >= 20.
    """
    h, n = groups.get(key, (0, 0))
    if type(h) is not int or type(n) is not int or not 0 <= h <= n:
        return None, n
    if method == "legacy":
        p, _ = rev.estimate(h, n)
        return p, n
    if method == "v21":
        p, _ = v21.estimate(groups, key)
        return p, n
    if method == "eb16":
        if n < MIN_SAMPLES:
            return None, n
        pairs = [(a, b) for a, b in groups.values() if type(a) is int and type(b) is int and 0 <= a <= b]
        successes = sum(a for a, _ in pairs)
        total = sum(b for _, b in pairs)
        if not total:
            return None, n
        prior = (successes + 10) / (total + 20)
        return (h + 16 * prior) / (n + 16), n
    raise ValueError(method)


def decide(arm, groups, key):
    """Pure bar-level decision for the group-table arms: (taken, p, ev)."""
    spec = ARMS[arm]
    method = spec["method"]
    if method == "confirmed":
        return True, None, None
    if method.startswith("model:"):
        raise ValueError("model arms are scored by the walk-forward validator")
    p, _ = estimate(groups, key, method)
    if p is None:
        return False, None, None
    ev = (1 + PAYOUT) * p - 1 - COST
    taken = ev > 0 if spec["ev"] else p >= spec["threshold"]
    return taken, p, ev


def history_window(arm, start):
    """Lookback start for training labels of this arm, or 0 for expanding history."""
    days = ARMS[arm]["window"]
    return start - days * 86400 if days else 0


def metrics(outcomes):
    """Chronological returns: 1 unit, win +0.80, loss -1, extra 0.01 stress per trade."""
    n = h = equity = peak = drawdown = 0
    for hit in outcomes:
        if hit is None:
            continue
        n += 1
        h += int(hit)
        equity += (PAYOUT if hit else -1) - COST
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return dict(
        vars(accuracy(n, h)),
        net=round(equity, 6),
        loss=round((n - h) * (1 + COST), 6),
        drawdown=round(drawdown, 6),
        stress=round(equity - n * COST, 6),
    )


def gates(base, trial, quarter_nets):
    """Per-period acceptance gates against the original rule (not against V21).

    Accuracy and net must not be lower, loss total and max drawdown must not increase,
    stress net must stay positive and at least two quarters must be profitable.
    """
    return dict(
        samples=bool(trial["samples"]),
        accuracy=bool(
            base["accuracy"] is not None
            and trial["accuracy"] is not None
            and trial["accuracy"] >= base["accuracy"]
        ),
        net=trial["net"] >= base["net"],
        loss=trial["loss"] <= base["loss"],
        drawdown=trial["drawdown"] <= base["drawdown"],
        stress=trial["stress"] > 0,
        quarters=sum(x > 0 for x in quarter_nets) >= 2,
    )


def opportunities(trial_total, v21_total):
    """Frozen opportunity gate: strictly more entries than V21 over the tested periods."""
    return bool(trial_total > v21_total)


def combined(periods):
    """Combine per-period results into the frozen pass/fail verdict.

    ``periods`` maps period name -> validator result (must contain ``arms`` and
    ``gates``).  The opportunity gate compares candidate entries with V21 entries across
    all tested periods; every other gate is applied per period.
    """
    names = list(periods)
    arms = list(periods[names[0]]["arms"])
    out = {}
    for arm in arms:
        per = {}
        for name in names:
            per[name] = dict(periods[name]["gates"][arm])
            per[name]["entries"] = periods[name]["arms"][arm]["samples"]
        total = sum(periods[name]["arms"][arm]["samples"] for name in names)
        v21_total = sum(periods[name]["arms"]["v21"]["samples"] for name in names)
        gates_ok = all(all(periods[name]["gates"][arm].values()) for name in names)
        opp = opportunities(total, v21_total)
        out[arm] = dict(
            per_period=per,
            entries=total,
            v21_entries=v21_total,
            opportunities=opp,
            all_gates=gates_ok,
            passed=bool(gates_ok and opp),
        )
    return out


# ---------------------------------------------------------------------------
# Minimal live-style candidate interface.  It mirrors the V21 preview / T-6 /
# mark lifecycle and keeps the existing risk controls untouched:
#   * T-60 preview and T-6 final recheck with the same depth book / index
#     refresh / fallback checks as V21;
#   * daily cap and opposite-side overlap guard (``allowed``);
#   * loss-streak pause state machine with leave-zone rearm (``update_risk``),
#     driven by the caller's existing risk object;
#   * the bar rule is the original ``rev.classify`` (no acceleration) and the
#     probability rule is the frozen primary: legacy (h+10)/(n+20), n>=20,
#     trailing 365-day history, p >= 0.56.
# Depth, T-6 and pause remain live-only controls; historical archives cannot
# exercise them.  The caller is expected to keep the existing production risk
# table and cooldown as-is.
# ---------------------------------------------------------------------------

from collections import defaultdict  # noqa: E402

from . import binance_intervals as slots  # noqa: E402
from .binance_wave import MAX_AGE  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS v22_checks(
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
   AND books>=3 AND support>=2 AND probability>=0.56)),
 CHECK(entry_at>=start AND entry_at<start+1),
 CHECK(settle_at>=start+600 AND settle_at<start+601)
);
CREATE TABLE IF NOT EXISTS v22_risk(
 id INTEGER PRIMARY KEY CHECK(id=1), settled REAL NOT NULL, streak INTEGER NOT NULL,
 paused INTEGER NOT NULL, left_zone INTEGER NOT NULL, asof REAL NOT NULL
);
"""


def history(db, now, cutoff=None):
    """Trailing 365-day cohort table from settled ``v22_checks`` rows.

    Mirrors the walk-forward audit: every checked extreme contributes a label
    (not only entered trades) once settled and before the 30-minute embargo.
    """
    cutoff = now - 1800 if cutoff is None else cutoff
    groups = defaultdict(lambda: [0, 0])
    for key, hits, n in db.execute(
        """SELECT cohort, sum((settle>entry)=(side='up')), count(*) FROM v22_checks
           WHERE version=? AND cohort IS NOT NULL AND entry IS NOT NULL AND settle IS NOT NULL
             AND entry<>settle AND settle_at<=? AND start>=?
           GROUP BY cohort""",
        (VERSION, cutoff, int(now) - ROLLING_DAYS * 86400),
    ):
        groups[key][0] += int(hits)
        groups[key][1] += int(n)
    return dict(groups)


def live_groups(db, calibration, start):
    """Quarter-frozen trailing-365-day cohort table for a live entry at ``start``.

    The pre-registered walk-forward audit refits once per calendar quarter: every
    entry in a quarter uses labels from the 365 days before that quarter's start,
    matured at least 30 minutes before the quarter boundary.  Live must use the same
    definition; a per-entry rolling window was tested post hoc and failed its gates
    (see output/Binance-V22-per-entry-rolling.md), so it is deliberately not used.

    Historical rows come from the timestamped calibration prior; labels recorded by
    the live process since the prior's ``until`` are merged by ``reversal.history``.
    Rule-rejected extremes count too; only entries need the rule.
    """
    quarter = quarter_start(start)
    cutoff = quarter - EMBARGO
    return rev.history(
        db,
        calibration,
        cutoff,
        left=quarter - ROLLING_DAYS * 86400,
        cutoff=cutoff,
    )


def quarter_start(at):
    """UTC calendar-quarter start (Jan/Apr/Jul/Oct 1 00:00) for an entry time."""
    moment = datetime.fromtimestamp(int(at), timezone.utc)
    month = ((moment.month - 1) // 3) * 3 + 1
    return int(datetime(moment.year, month, 1, tzinfo=timezone.utc).timestamp())


def quarter_window(at):
    """Training-label window used by the current quarter's frozen prior."""
    quarter = quarter_start(at)
    return dict(
        quarter_start=quarter,
        left=quarter - ROLLING_DAYS * 86400,
        cutoff=quarter - EMBARGO,
    )


def calibration_meta(db, calibration):
    """Small, JSON-safe description of the rolling prior currently in use."""
    rows = calibration.get("rows") or []
    until = calibration.get("until", 0)
    live = 0
    if until:
        live = db.execute(
            """SELECT count(*) FROM interval_reversals WHERE version=?
               AND start>=? AND settle_at IS NOT NULL AND entry<>settle""",
            (rev.VERSION, until),
        ).fetchone()[0]
    return dict(
        rows=len(rows),
        start=calibration.get("start", 0),
        until=until,
        last_label=calibration.get("last_label"),
        live_rows=int(live),
    )


_VALIDATION = None


def validation_summary():
    """Compact, frozen three-period audit for the live dashboard/iOS card."""
    global _VALIDATION
    if _VALIDATION is not None:
        return _VALIDATION
    periods = (
        ("main", "2023–2024 主检", "指数结算", "Binance-V22-audit.json"),
        ("replication", "2021 复核", "指数结算", "Binance-V22-replication.json"),
        ("unseen", "2019 未见", "现货开盘近似", "Binance-V22-unseen.json"),
    )
    out = []
    fields = ("samples", "hits", "accuracy", "net", "loss", "drawdown", "stress")
    for key, label, settlement, name in periods:
        try:
            doc = json.loads((Path(__file__).parent / "output" / name).read_text())
        except (OSError, ValueError):
            return None
        arms = {
            arm: {field: doc["arms"][arm][field] for field in fields}
            for arm in ("original", "v21", "v22_primary")
        }
        out.append(
            dict(
                key=key,
                label=label,
                settlement=settlement,
                arms=arms,
                gates=doc["gates"]["v22_primary"],
                quarter_nets=doc.get("quarter_nets", {}).get("v22_primary"),
                passed=doc["primary"]["passed"],
            )
        )
    _VALIDATION = dict(
        version=VERSION,
        passed=all(p["passed"] for p in out),
        primary=PRIMARY,
        threshold=THRESHOLD,
        window_days=ROLLING_DAYS,
        periods=out,
        limits=[
            "2019 用现货开盘方向近似，不是指数结算；样本 28 笔偏小。",
            "365 天窗口敏感；270/400/500 天开发期表现明显更差。",
            "验证口径为每季初用过去 365 天标签重估、季内冻结；逐入场滚动复核曾失败（主检 49 笔 57.14%、回撤 6.68），未采用。",
            "历史只覆盖 900 秒整分钟子集；线上 450 秒可重叠 150 秒，反向限制、冷却、连错暂停、深度、T−6 与每日上限需前瞻核对。",
            "2026-12-26 日档缺失：先验最后标签为 12-25 17:45 UTC，实盘标签从 12-27 00:15 UTC 起，约 30.5 小时缺口（约 0.2–0.3%）。",
            "机会数 117 仅在合计口径多于 V21 的 105；相对原版 122 少 5 笔。",
            "p≥0.56 略低于含成本保本线 56.111%，p=0.56 的边缘事件会放行。",
            "历史模拟不构成收益承诺，无真实兑付或手续费账单。",
        ],
    )
    return _VALIDATION


def risk_state(db):
    row = db.execute("SELECT * FROM v22_risk WHERE id=1").fetchone()
    if not row:
        return dict(streak=0, paused=False, left_zone=False, asof=0)
    return dict(streak=row[2], paused=bool(row[3]), left_zone=bool(row[4]), asof=row[5])


def update_risk(db, now, bar=None, *, trial=True):
    """Same stop/rearm state machine as ``reversal.update_risk`` on v22 tables."""
    row = db.execute("SELECT * FROM v22_risk WHERE id=1").fetchone()
    if row:
        _, cursor, streak, paused, left, last = row
    else:
        cursor = streak = paused = left = last = 0
    results = db.execute(
        """SELECT settle_at, (settle>entry)=(side='up') FROM v22_checks
           WHERE version=? AND entered=1 AND settle<>entry AND settle_at>? AND settle_at<=?
           ORDER BY settle_at DESC""" + ("" if row else " LIMIT 3"),
        (VERSION, cursor, now),
    ).fetchall()
    for at, hit in reversed(results):
        cursor = at
        if paused:
            continue
        streak = 0 if hit else streak + 1
        if streak >= 3:
            paused, left, last = 1, 0, at
    if paused and bar:
        asof, loc = bar
        if last < asof <= now and 0 <= now - asof < 66 and 0 <= loc <= 1:
            last = asof
            if 0.10 < loc < 0.90:
                left = 1
            elif left:
                streak = paused = left = 0
    state = (1, cursor, streak, paused, left, last)
    if not row or tuple(row) != state:
        db.execute("INSERT OR REPLACE INTO v22_risk VALUES(?,?,?,?,?,?)", state)
    return dict(streak=streak, paused=bool(paused), left_zone=bool(left), asof=last)


def plan(f, side, risk, groups):
    """Frozen bar-level decision: no acceleration gate, p >= 0.56, 365d groups."""
    d = dict(
        side=rev.extreme(f.get("loc")),
        reason="location",
        probability=None,
        ev=None,
        samples=0,
        cohort=None,
    )
    if not d["side"] or not f.get("reversal") or not f.get("direction_inputs"):
        return d
    key, reason = rev.classify(f, d["side"])
    if not reason:
        prob, n = estimate(groups, key, "legacy")
        ev = (1 + PAYOUT) * prob - 1 - COST if prob is not None else None
        d.update(probability=prob, ev=ev, samples=n)
        if risk["paused"]:
            reason = "paused"
        elif not rev.pressure(f, d["side"]):
            reason = "book"
        elif prob is None:
            reason = "samples"
        elif prob < ARMS["v22_primary"]["threshold"]:
            reason = "probability"
        elif side != d["side"]:
            reason = "eligibility"
    return dict(d, reason=reason, cohort=key)


def allowed(db, t, side):
    left, right = slots.day_bounds(t)
    rows = db.execute(
        """SELECT start,side FROM v22_checks WHERE entered=1 AND version=?
                       AND start>=? AND start<? ORDER BY start DESC""",
        (VERSION, min(left, t - 600), min(t, right)),
    ).fetchall()
    return sum(at >= left for at, _ in rows) < slots.DAILY_ENTRY_CAP and not any(
        at + 600 > t and last != side for at, last in rows
    )


def get_preview(db, t):
    row = db.execute(
        "SELECT * FROM v22_checks WHERE start=? AND version=?", (t, VERSION)
    ).fetchone()
    return dict(row) if row else None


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
        """INSERT INTO v22_checks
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


def confirmed(f, side, risk, setup):
    """T-6 recheck: same bar/depth-side checks as V21, threshold is p >= 0.56."""
    if (
        not setup
        or risk["paused"]
        or not side
        or not f.get("fresh")
        or setup["side"] != side
        or setup["version"] != VERSION
        or setup["reason"]
        or setup["probability"] is None
        or setup["probability"] < ARMS["v22_primary"]["threshold"]
        or not rev.pressure(f, side)
        or rev.extreme(f.get("loc")) != side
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


def final(t, now, f, tick, side, risk, setup):
    """T-6 final confirmation before the boundary; same depth/index rules as V21."""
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
        elif not confirmed(f, side, risk, setup):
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
            """UPDATE v22_checks SET entry=?,entry_at=?,final_at=?,final_book=?,final_bid=?,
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
            """UPDATE v22_checks SET settle=?,settle_at=? WHERE start=? AND version=?
                      AND entry IS NOT NULL AND settle IS NULL""",
            (price, at, t - 600, VERSION),
        )
