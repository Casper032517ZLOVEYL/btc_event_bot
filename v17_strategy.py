"""V17 strategy lab: honest post-hoc diagnostics and pre-registered low-frequency tests.

Research module only. It never trades, never opens a network connection and never
writes to a ledger/database; the legacy OKX 72h SQLite file is opened read-only.

Pre-registration was written to ``output/OKX-STRATEGY-REVIEW.md`` at
2026-12-24 03:32 UTC, before any new-strategy PnL was computed.  It fixes:

* data: 22 cached symbols, 5m bars 2026-09-17 00:00 -> 2026-12-20 23:55 UTC;
* split: dev 2026-09-17 -> 2026-11-16 (60d), val 2026-11-16 -> 2026-12-21 (35d);
* costs: 5 bps fee + 1 bp adverse slippage per side; 2x stress = 10 bps + 2 bps;
  cached 8h funding charged when a position is held across a funding time;
* candidates: current 5m EMA baseline (with/without a V4-style risk overlay),
  H1 4h Donchian breakout, H2 cross-sectional 7d momentum, H3 4h Bollinger
  mean reversion.  No parameter scan after seeing results;
* token coverage: configurable daily token + runtime budget, safety multiple
  (default 2.0, floor 1.5), optional tax reserve, all applied to net PnL.

Run from the workspace root::

    python3 -m btc_event_bot.v17_strategy             # full research, text summary
    python3 -m btc_event_bot.v17_strategy --json      # machine-readable metrics
    python3 -m btc_event_bot.v17_strategy --token-budget 1.0 --runtime-cost 0 --safety-multiple 2.0

Any number printed here is a historical bar-replay estimate, not a promise of
future returns.  Five-minute bars cannot reproduce intrabar path, queue/depth,
real fills, exchange liquidation engines or live confirmation.
"""
from __future__ import annotations

import argparse
import bisect
import heapq
import json
import math
import os
import random
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .okx_swaps import COINS, STOCKS, SYMBOLS, setup, trend
from .swap_paper import CAPITAL, FEE, MAX_POSITIONS, SLIP, TIERS

# ---------------------------------------------------------------------------
# Fixed pre-registered constants
# ---------------------------------------------------------------------------
HOUR = 3600
DAY = 86400
PERIOD_SECONDS = 300
HOLD_SECONDS = 1800
MAX_DAILY_LOSS = 0.02          # V4-style daily loss pause, UTC+8 day
MAX_DRAWDOWN = 0.08            # V4-style equity peak drawdown halt
SAME_SIDE_WAIT = 900           # same symbol cooldown after a close
OVERLAY_RISK = 0.0025          # V3/V4 single-trade risk, half of the 72h trial
LEGACY_RISK = 0.005            # current 72h trial risk (0.5%)
SLIP_BASE = SLIP               # 1 bp
FEE_BASE = FEE                 # 5 bps

DEFAULT_CACHE_DIR = Path(
    os.environ.get(
        "BTC_OKX_V3_CACHE",
        str(Path.home() / "Library/Application Support/BTCSignal/data/okx-v3"),
    )
).expanduser()
def _default_legacy_db():
    """Keep the V17 audit pinned to the first archived round after a restart."""
    configured = os.environ.get("BTC_OKX72_DB")
    if configured:
        return Path(configured).expanduser()
    live = Path.home() / "Library/Application Support/BTCSignal/data/btc-index.okx72.sqlite3"
    # After restarting the live paper ledger, the legacy 299-trade round is
    # preserved under paper-archive/. Prefer archives so this research remains
    # reproducible instead of silently switching to the new round's trades.
    archives = sorted((live.parent / "paper-archive").glob(f"{live.stem}-*.sqlite3"))
    return archives[0] if archives else live


DEFAULT_LEGACY_DB = _default_legacy_db()

DEFAULT_TOKEN_BUDGET = 1.0     # USDT/day placeholder -- NOT the user's bill
DEFAULT_RUNTIME_COST = 0.0
DEFAULT_SAFETY_MULTIPLE = 2.0
DEFAULT_TAX_RESERVE_RATE = 0.0
EXAMPLE_TAX_SENSITIVITY = 0.20


def utc_timestamp(text: str) -> int:
    """UTC minute timestamp from ``YYYY-MM-DD HH:MM``."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


def utc_text(ts: float, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime(fmt)


DATA_START = utc_timestamp("2026-09-17 00:00")
DEV_START = DATA_START
DEV_END = utc_timestamp("2026-11-16 00:00")
VAL_END = utc_timestamp("2026-12-21 00:00")
SPLITS = {"dev": (DEV_START, DEV_END), "val": (DEV_END, VAL_END)}
SYMBOL_ORDER = list(SYMBOLS.values())
assert len(SYMBOL_ORDER) == len(COINS) + len(STOCKS) == 22


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _safe_div(a: float, b: float):
    return a / b if b else None


def _slice_sum(times, rates, opened: float, closed: float) -> float:
    """Sum funding rates at timestamps ``opened < t <= closed``."""
    if not times:
        return 0.0
    lo = bisect.bisect_right(times, opened)
    hi = bisect.bisect_right(times, closed)
    return math.fsum(rates[lo:hi]) if hi > lo else 0.0


def _funding_cost(times, rates, opened: float, exit_time: float, notional: float, side: int) -> float:
    """Funding cost: positive rate means longs pay shorts (subtract from net PnL)."""
    return side * _slice_sum(times, rates, opened, exit_time) * notional


def _next_funding(times, opened: float):
    if not times:
        return None
    idx = bisect.bisect_right(times, opened)
    return times[idx] if idx < len(times) else None


def _pstdev(values):
    if len(values) < 2:
        return 0.0
    return statistics.pstdev(values)


# ---------------------------------------------------------------------------
# Market cache loading (read-only)
# ---------------------------------------------------------------------------
def resample(bars, seconds: int):
    """Aggregate 5m OHLCV bars (t, o, h, l, c, v), aligned to UTC epoch boundaries."""
    out = []
    cur = None
    for b in bars:
        bucket = b[0] - (b[0] % seconds)
        if cur is None or bucket != cur[0]:
            if cur is not None:
                out.append((cur[0], cur[1], cur[2], cur[3], cur[4], cur[5]))
            cur = [bucket, b[1], b[2], b[3], b[4], b[5]]
        else:
            cur[2] = max(cur[2], b[2])
            cur[3] = min(cur[3], b[3])
            cur[4] = b[4]
            cur[5] += b[5]
    if cur is not None:
        out.append((cur[0], cur[1], cur[2], cur[3], cur[4], cur[5]))
    return out


def _check_grid(bars, start: int, end: int, step: int, label: str):
    if len(bars) != (end - start) // step:
        raise ValueError(f"{label} 根数不符: {len(bars)} != {(end - start)//step}")
    for i, b in enumerate(bars):
        if b[0] != start + i * step:
            raise ValueError(f"{label} 时间网格缺口/错位 at index {i}: {b[0]}")


def load_market(cache_dir=None):
    """Merge the per-window bars-* cache chunks into a clean, validated market dict.

    The cache directories are named with generation offsets, not exact bar
    timestamps, so chunks are merged by timestamp.  All I/O is read-only.
    """
    cache = Path(cache_dir or DEFAULT_CACHE_DIR).expanduser()
    if not cache.is_dir():
        raise FileNotFoundError(f"缓存目录不存在: {cache}")
    dirs = sorted(p for p in cache.iterdir() if p.is_dir() and p.name.startswith("bars-"))
    if not dirs:
        raise FileNotFoundError(f"缓存目录没有 bars-*: {cache}")

    raw = defaultdict(dict)
    funding_raw = defaultdict(dict)
    specs = None
    for d in dirs:
        spec_file = d / "specs.json"
        if spec_file.exists() and specs is None:
            specs = json.loads(spec_file.read_text())
        fund_file = d / "funding.json"
        if fund_file.exists():
            payload = json.loads(fund_file.read_text())
            for sym, rows in payload.items():
                for ts, rate in rows.items():
                    funding_raw[sym][int(ts)] = float(rate)
        for f in d.glob("*.json"):
            sym = f.stem
            if sym in ("specs", "funding", "model") or sym not in SYMBOL_ORDER:
                continue
            rows = json.loads(f.read_text())
            for r in rows:
                if len(r) < 5:
                    continue
                t = int(r[0])
                raw[sym][t] = (t, float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                               float(r[5]) if len(r) > 5 else 0.0)
    if specs is None:
        raise ValueError("缓存缺少 specs.json")
    missing = [s for s in SYMBOL_ORDER if s not in raw]
    if missing:
        raise ValueError(f"缓存缺少标的: {missing}")

    bars = {}
    for sym in SYMBOL_ORDER:
        series = [raw[sym][t] for t in sorted(raw[sym])]
        _check_grid(series, DATA_START, VAL_END, PERIOD_SECONDS, f"5m {sym}")
        bars[sym] = series

    bars1h = {}
    bars4h = {}
    for sym in SYMBOL_ORDER:
        h = resample(bars[sym], HOUR)
        _check_grid(h, DATA_START, VAL_END, HOUR, f"1h {sym}")
        bars1h[sym] = h
        b4 = resample(bars[sym], 14400)
        _check_grid(b4, DATA_START, VAL_END, 14400, f"4h {sym}")
        bars4h[sym] = b4

    funding = {}
    for sym in SYMBOL_ORDER:
        series = sorted(funding_raw.get(sym, {}).items())
        funding[sym] = (tuple(t for t, _ in series), tuple(r for _, r in series))

    ticks = {sym: float(specs[sym]["tickSz"]) for sym in SYMBOL_ORDER}
    return dict(
        symbols=list(SYMBOL_ORDER), bars=bars, bars1h=bars1h, bars4h=bars4h,
        funding=funding, ticks=ticks, specs=specs,
        start=DATA_START, end=VAL_END, n=len(bars[SYMBOL_ORDER[0]]),
        cache_dir=str(cache), funding_points={s: len(funding[s][0]) for s in SYMBOL_ORDER},
    )


# ---------------------------------------------------------------------------
# Metrics, coverage and bootstrap
# ---------------------------------------------------------------------------
def trade_stats(trades, start: float, end: float, curve=None, principal: float = CAPITAL):
    """Aggregate realized trade statistics for one evaluation period."""
    nets = [float(t["net"]) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    flats = len(nets) - len(wins) - len(losses)
    total = math.fsum(nets)
    gross = math.fsum(float(t.get("gross", 0.0)) for t in trades)
    fees = math.fsum(float(t.get("fees", 0.0)) for t in trades)
    funding = math.fsum(float(t.get("funding", 0.0)) for t in trades)
    days = (end - start) / DAY
    max_dd = None
    if curve:
        peak = principal
        worst = 0.0
        for _, eq in curve:
            peak = max(peak, eq)
            if peak > 0:
                worst = max(worst, 1.0 - eq / peak)
        max_dd = worst
    return dict(
        trades=len(nets), wins=len(wins), losses=len(losses), flats=flats,
        win_rate=len(wins) / len(nets) if nets else None,
        net=total, gross=gross, fees=fees, funding=funding,
        return_pct=total / principal * 100.0,
        avg_trade=total / len(nets) if nets else None,
        avg_win=sum(wins) / len(wins) if wins else None,
        avg_loss=sum(losses) / len(losses) if losses else None,
        profit_factor=(sum(wins) / abs(sum(losses))) if losses else None,
        payoff=(sum(wins) / len(wins)) / abs(sum(losses) / len(losses)) if wins and losses else None,
        max_dd=max_dd, days=days,
        daily_net=total / days if days else None,
        independent_batches=len({round(float(t["opened"])) for t in trades}),
        first_open=min((t["opened"] for t in trades), default=None),
        last_close=max((t["closed"] for t in trades), default=None),
    )


def daily_pnl(trades, start: float, end: float):
    """UTC calendar-day realized PnL list covering [start, end)."""
    n_days = int(round((end - start) / DAY))
    out = [0.0] * n_days
    for t in trades:
        idx = int(t["closed"] // DAY) - int(start // DAY)
        if 0 <= idx < n_days:
            out[idx] += float(t["net"])
    return out


def block_bootstrap(daily, block: int = 5, reps: int = 5000, seed: int = 17):
    """Moving-block bootstrap of summed daily PnL (descriptive uncertainty only)."""
    n = len(daily)
    if n == 0:
        return None
    block = max(1, min(block, n))
    rng = random.Random(seed)
    totals = []
    for _ in range(reps):
        total = 0.0
        take = 0
        while take < n:
            s = rng.randrange(0, n - block + 1)
            seg = daily[s:s + block]
            use = min(block, n - take)
            total += sum(seg[:use])
            take += use
        totals.append(total)
    totals.sort()
    p05 = totals[int(0.05 * (len(totals) - 1))]
    p50 = totals[int(0.50 * (len(totals) - 1))]
    p95 = totals[int(0.95 * (len(totals) - 1))]
    p_le0 = sum(1 for x in totals if x <= 0) / len(totals)
    return dict(block=block, reps=reps, seed=seed, p05=p05, p50=p50, p95=p95,
                p_le_zero=p_le0)


def coverage_metrics(net: float, days: float, token_budget: float = DEFAULT_TOKEN_BUDGET,
                     runtime_cost: float = DEFAULT_RUNTIME_COST,
                     safety_multiple: float = DEFAULT_SAFETY_MULTIPLE,
                     tax_reserve_rate: float = DEFAULT_TAX_RESERVE_RATE):
    """Token/runtime cost coverage using net PnL after fees and funding.

    ``net`` is already net of trading fees and funding.  ``tax_reserve_rate`` is
    a configurable reserve on positive net, not an actual tax rate.  A strategy
    passes the coverage gate only when ``coverage_multiple >= safety_multiple``
    (and the safety multiple itself should be at least the 1.5 hard floor).
    """
    tax_reserve = max(0.0, net) * tax_reserve_rate
    net_after_tax = net - tax_reserve
    daily_net = net_after_tax / days if days else 0.0
    daily_cost = token_budget + runtime_cost
    coverage = daily_net / daily_cost if daily_cost > 0 else None
    required_daily_net = daily_cost * safety_multiple
    affordable_daily_cost = max(0.0, daily_net) / safety_multiple if safety_multiple > 0 else None
    return dict(
        token_budget=token_budget, runtime_cost=runtime_cost, daily_cost=daily_cost,
        safety_multiple=safety_multiple, tax_reserve_rate=tax_reserve_rate,
        tax_reserve=tax_reserve, net_after_tax_reserve=net_after_tax,
        daily_net=daily_net, required_daily_net=required_daily_net,
        coverage_multiple=coverage,
        affordable_daily_cost=affordable_daily_cost,
        coverage_pass=bool(coverage is not None and coverage >= safety_multiple
                           and safety_multiple >= 1.5),
    )


# ---------------------------------------------------------------------------
# Legacy 72h ledger diagnostics + post-hoc risk overlay replay
# ---------------------------------------------------------------------------
LEGACY_OVERLAYS = [
    dict(key="baseline", label="原轮（无叠加）", dd=None, day=None, max_side=None,
         max_pos=MAX_POSITIONS, cooldown=0, risk_mult=1.0),
    dict(key="dd_only", label="仅 8%回撤停机", dd=MAX_DRAWDOWN, day=None,
         max_side=None, max_pos=MAX_POSITIONS, cooldown=0, risk_mult=1.0),
    dict(key="day_only", label="仅 2%日亏暂停（UTC+8）", dd=None, day=MAX_DAILY_LOSS,
         max_side=None, max_pos=MAX_POSITIONS, cooldown=0, risk_mult=1.0),
    dict(key="dd_day", label="8%回撤停机 + 2%日亏暂停", dd=MAX_DRAWDOWN, day=MAX_DAILY_LOSS,
         max_side=None, max_pos=MAX_POSITIONS, cooldown=0, risk_mult=1.0),
    dict(key="caps", label="8%回撤 + 2%日亏 + 同向≤2/总仓≤5/同标的900s冷却",
         dd=MAX_DRAWDOWN, day=MAX_DAILY_LOSS, max_side=2, max_pos=MAX_POSITIONS,
         cooldown=SAME_SIDE_WAIT, risk_mult=1.0),
    dict(key="v4_full", label="V4式全叠加 + 单笔风险减半（0.25%）", dd=MAX_DRAWDOWN,
         day=MAX_DAILY_LOSS, max_side=2, max_pos=MAX_POSITIONS, cooldown=SAME_SIDE_WAIT,
         risk_mult=0.5),
    dict(key="v4_tighter", label="V4式全叠加 + 总仓≤3 + 风险减半", dd=MAX_DRAWDOWN,
         day=MAX_DAILY_LOSS, max_side=2, max_pos=3, cooldown=SAME_SIDE_WAIT,
         risk_mult=0.5),
    dict(key="risk_half_only", label="仅单笔风险减半", dd=None, day=None, max_side=None,
         max_pos=MAX_POSITIONS, cooldown=0, risk_mult=0.5),
]


def load_legacy_trades(db_path=None):
    """Read closed trades from the old 72h ledger with a read-only URI."""
    path = Path(db_path or DEFAULT_LEGACY_DB).expanduser()
    result = dict(available=False, path=str(path), trades=[], trial=None,
                  skips=0, read_error=None)
    if not path.is_file():
        result["read_error"] = "账本不存在"
        return result
    try:
        con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            trial = con.execute("SELECT * FROM trial WHERE id=1").fetchone()
            rows = con.execute(
                "SELECT * FROM trades WHERE closed IS NOT NULL ORDER BY opened, id"
            ).fetchall()
            skips = con.execute("SELECT COUNT(*) FROM skips").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as exc:
        result["read_error"] = f"{type(exc).__name__}: {exc}"
        return result
    result.update(available=True, trades=[dict(r) for r in rows],
                  trial=dict(trial) if trial is not None else None, skips=int(skips))
    return result


def replay_legacy_overlays(trades, principal: float = CAPITAL):
    """Event-driven post-hoc replay of risk rules over already-executed trades.

    This is deliberately only a replay of the *existing* 299 fills.  Skipped
    trades do not free a slot for a later re-entry that the old trial never
    took, so it is not a counterfactual strategy simulation and definitely not
    out-of-sample evidence.  Drawdown is measured on realized closed-trade
    equity, not mark-to-market, and intrabar floating excursions are invisible.
    """
    ordered = sorted(trades, key=lambda t: (float(t["opened"]), int(t["id"])))
    results = []
    for cfg in LEGACY_OVERLAYS:
        cash = principal
        peak = principal
        halted = False
        halted_at = None
        paused = False
        day_key = None
        day_start = principal
        open_count = 0
        open_sides = {1: 0, -1: 0}
        last_close = {}
        heap = []
        accepted = []
        rejected = defaultdict(int)
        curve = [(None, cash)]
        seq = 0
        peak_dd = 0.0

        def roll_day(t):
            nonlocal day_key, day_start, paused
            day = int((t + 28800) // DAY)   # UTC+8 calendar day, as v4_policy
            if day != day_key:
                day_key = day
                day_start = cash
                paused = False

        def close_events(until):
            nonlocal cash, peak, halted, halted_at, paused, open_count, peak_dd
            while heap and heap[0][0] <= until:
                closed_at, _, side, net, fees = heapq.heappop(heap)
                roll_day(closed_at)
                cash += net
                open_count -= 1
                open_sides[side] -= 1
                peak = max(peak, cash)
                peak_dd = max(peak_dd, 1.0 - cash / peak if peak > 0 else 0.0)
                if cfg["dd"] is not None and not halted and cash <= peak * (1 - cfg["dd"]):
                    halted = True
                    halted_at = closed_at
                if cfg["day"] is not None and not paused and cash <= day_start * (1 - cfg["day"]):
                    paused = True
                curve.append((closed_at, cash))

        for tr in ordered:
            opened = float(tr["opened"])
            closed = float(tr["closed"])
            close_events(opened)
            roll_day(opened)
            side = int(tr["side"])
            symbol = tr["symbol"]
            reason = None
            if halted:
                reason = "halted"
            elif paused:
                reason = "day_paused"
            elif cfg["max_side"] is not None and open_sides[side] >= cfg["max_side"]:
                reason = "same_side_cap"
            elif open_count >= cfg["max_pos"]:
                reason = "total_cap"
            elif cfg["cooldown"] and opened - last_close.get(symbol, -1e18) < cfg["cooldown"]:
                reason = "cooldown"
            if reason is not None:
                rejected[reason] += 1
                continue
            scale = cfg["risk_mult"]
            net = float(tr["net"]) * scale
            fees = float(tr.get("fees") or 0.0) * scale
            accepted.append(dict(tr, net=net, fees=fees, accepted_index=len(accepted)))
            last_close[symbol] = closed
            open_count += 1
            open_sides[side] += 1
            seq += 1
            heapq.heappush(heap, (closed, seq, side, net, fees))
        close_events(float("inf"))

        nets = [a["net"] for a in accepted]
        wins = [x for x in nets if x > 0]
        losses = [x for x in nets if x < 0]
        total = math.fsum(nets)
        # realized-equity curve max drawdown
        eq_peak = principal
        realized_dd = 0.0
        for _, eq in curve[1:]:
            eq_peak = max(eq_peak, eq)
            realized_dd = max(realized_dd, 1.0 - eq / eq_peak if eq_peak > 0 else 0.0)
        results.append(dict(
            key=cfg["key"], label=cfg["label"], config=cfg,
            trades=len(accepted), rejected=sum(rejected.values()),
            rejected_detail=dict(rejected), net=total,
            return_pct=total / principal * 100.0,
            fees=math.fsum(a["fees"] for a in accepted),
            funding=math.fsum(float(a.get("funding") or 0.0) * cfg["risk_mult"] for a in accepted),
            wins=len(wins), losses=len(losses),
            win_rate=len(wins) / len(accepted) if accepted else None,
            profit_factor=(sum(wins) / abs(sum(losses))) if losses else None,
            ending_equity=principal + total,
            max_dd_realized=realized_dd,
            max_dd_official=None,
            halted=halted, halted_at=halted_at,
            accepted=[a["id"] for a in accepted],
            first_close=(min((a["closed"] for a in accepted), default=None)),
            last_close=(max((a["closed"] for a in accepted), default=None)),
        ))
    return results


# ---------------------------------------------------------------------------
# Baseline: bar-level replay of the current 5m EMA9/21 trial strategy
# ---------------------------------------------------------------------------
def precompute_ema_signals(market):
    """Run ``okx_swaps.setup`` on every completed 5m bar, storing watch plans only.

    A plan computed from bars ending at index ``i`` is valid for entry during bar
    ``i+1`` (``until == bar_i_open + 600``).  Only plans that pass the live
    rule's own status filter are kept.  The 2x cost stress reuses these plans.
    """
    signals = defaultdict(list)
    for sym in market["symbols"]:
        b = market["bars"][sym]
        tick = market["ticks"][sym]
        for i in range(149, len(b) - 1):
            plan = setup(b[i - 149:i + 1], tick)
            if plan.get("status") != "watch":
                continue
            until = int(plan["until"])
            if until != b[i][0] + 600:
                raise ValueError(f"unexpected plan validity for {sym} at {i}: {until}")
            signals[i + 1].append((sym, dict(
                side=int(plan["side"]),
                entry=(float(plan["entry"][0]), float(plan["entry"][1])),
                stop=(float(plan["stop"][0]), float(plan["stop"][1])),
                take=(float(plan["take"][0]), float(plan["take"][1])),
                atr=float(plan["atr"]), ratio=float(plan["ratio"]), until=until,
            )))
    return dict(signals)


def _ema_band_entry(bar, plan, side, slip_mult):
    """Conservatively fill a watch plan inside the next 5m bar, or return None."""
    o, h, l, c = bar[1], bar[2], bar[3], bar[4]
    lo, hi = plan["entry"]
    if side > 0:
        if o < lo:
            return None
        if o <= hi:
            ref = o
        elif l <= hi:
            ref = hi
        else:
            return None
        return ref * (1 + SLIP * slip_mult)
    if o > hi:
        return None
    if o >= lo:
        ref = o
    elif h >= lo:
        ref = lo
    else:
        return None
    return ref * (1 - SLIP * slip_mult)


def _ema_is_reversal(sym_bars, sym, i, side):
    window = sym_bars[sym][i - 149:i + 1]
    closes = [b[4] for b in window]
    short = trend(closes)[0]
    slow = [b[4] for b in window if (b[0] + PERIOD_SECONDS) % 900 == 0]
    long = trend(slow)[0] if len(slow) >= 2 else 0
    return short == long == -side


def run_ema_backtest(market, signals, start, end, *, overlay=False, cost_mult=1.0,
                     principal=CAPITAL):
    """Bar-level replay of the current EMA trial, optionally with the V4-style risk overlay.

    Entry signals are pre-computed once from ``okx_swaps.setup``; under the 2x
    cost stress the same plans are reused (so the stress is slightly optimistic:
    setups whose edge disappears at double cost are not re-rejected).  Exits are
    evaluated on later 5m bars only; no same-bar stop after entry; intrabar order
    is unknown and stop is assumed to hit before take when both are touched.
    Liquidation is an isolated-margin approximation.  No depth/lot-size/queue
    modelling, no live quote confirmation.  This is a rule-screening replay.
    """
    symbols = market["symbols"]
    bars = market["bars"]
    ticks = market["ticks"]
    funding = market["funding"]
    t0 = market["start"]
    si = int(round((start - t0) / PERIOD_SECONDS))
    ei = int(round((end - t0) / PERIOD_SECONDS))
    if si < 0 or ei > market["n"] or si >= ei:
        raise ValueError("invalid period for cached bars")
    risk_pct = OVERLAY_RISK if overlay else LEGACY_RISK
    fee_rate = FEE * cost_mult
    slip_mult = cost_mult

    cash = float(principal)
    positions = {}
    trades = []
    curve = []
    peak = float(principal)
    halted = False
    halted_at = None
    paused = False
    day_key = int((start + 28800) // DAY)
    day_start = float(principal)
    prev_equity = float(principal)
    last_close = {}
    max_concurrent = 0
    entry_ref_extreme = 0.0

    def unrealized(pos, mark, at_time):
        times, rates = funding[pos["symbol"]]
        fund = _funding_cost(times, rates, pos["opened"], at_time, pos["notional"], pos["side"])
        fees = (pos["entry"] + mark) * pos["qty"] * fee_rate
        return pos["side"] * (mark - pos["entry"]) * pos["qty"] - fees - fund

    def close_position(pos, exit_price, t_close, reason, *, closed_bar_open=None):
        nonlocal cash
        times, rates = funding[pos["symbol"]]
        if reason == "模拟强平":
            funding_cost = _funding_cost(times, rates, pos["opened"], t_close,
                                         pos["notional"], pos["side"])
            fees = pos["entry"] * pos["qty"] * fee_rate
            gross = -pos["margin"]
            net = gross - fees - funding_cost
        else:
            funding_cost = _funding_cost(times, rates, pos["opened"], t_close,
                                         pos["notional"], pos["side"])
            fees = (pos["entry"] + exit_price) * pos["qty"] * fee_rate
            gross = pos["side"] * (exit_price - pos["entry"]) * pos["qty"]
            net = gross - fees - funding_cost
        cash += net
        trade = dict(symbol=pos["symbol"], side=pos["side"], entry=pos["entry"],
                     exit=exit_price, qty=pos["qty"], notional=pos["notional"],
                     opened=pos["opened"], closed=t_close, reason=reason,
                     gross=gross, fees=fees, funding=funding_cost, net=net)
        trades.append(trade)
        last_close[pos["symbol"]] = t_close
        return trade

    for i in range(si, ei):
        t = t0 + i * PERIOD_SECONDS
        T = t + PERIOD_SECONDS

        # --- 1. exits on this bar (only for positions opened on earlier bars) ---
        for sym in list(positions):
            p = positions[sym]
            b = bars[sym][i]
            o, h, l, c = b[1], b[2], b[3], b[4]
            side = p["side"]
            reason = None
            exit_price = None
            if side == 1 and l <= p["liq"]:
                close_position(p, p["liq"], T, "模拟强平")
                del positions[sym]
                continue
            if side == -1 and h >= p["liq"]:
                close_position(p, p["liq"], T, "模拟强平")
                del positions[sym]
                continue
            stop, take = p["stop"], p["take"]
            if side == 1:
                if o <= stop:
                    exit_price, reason = o, "止损"
                elif l <= stop:
                    exit_price, reason = stop, "止损"
                elif o >= take:
                    exit_price, reason = o, "止盈"
                elif h >= take:
                    exit_price, reason = take, "止盈"
            else:
                if o >= stop:
                    exit_price, reason = o, "止损"
                elif h >= stop:
                    exit_price, reason = stop, "止损"
                elif o <= take:
                    exit_price, reason = o, "止盈"
                elif l <= take:
                    exit_price, reason = take, "止盈"
            if exit_price is not None:
                exit_price *= (1 - side * SLIP * slip_mult)
                close_position(p, exit_price, T, reason)
                del positions[sym]
                continue
            if T >= p["funding_at"] - 60:
                reason = "资金费前退出" if T < p["funding_at"] else "跨资金费时点 · 费用待核"
            elif T - p["opened"] >= HOLD_SECONDS:
                reason = "持仓超时"
            elif _ema_is_reversal(bars, sym, i, side):
                reason = "趋势反转"
            if reason:
                exit_price = c * (1 - side * SLIP * slip_mult)
                close_position(p, exit_price, T, reason)
                del positions[sym]

        # --- 2. mark-to-market equity, peak, daily pause / drawdown halt ---
        def mark_equity(at_time):
            eq = cash
            for s, p in positions.items():
                eq += unrealized(p, bars[s][i][4], at_time)
            return eq

        equity = mark_equity(T)
        day = int((T + 28800) // DAY)
        if overlay:
            if day != day_key:
                day_key = day
                day_start = prev_equity
                paused = False
            peak = max(peak, equity)
            if not halted and equity <= peak * (1 - MAX_DRAWDOWN):
                halted = True
                halted_at = T
            if not paused and equity <= day_start * (1 - MAX_DAILY_LOSS):
                paused = True
        else:
            peak = max(peak, equity)
            if not halted and equity <= principal * 0.8:
                halted = True
                halted_at = T
        prev_equity = equity

        # --- 3. entries at this bar from plans computed on the previous bar ---
        if i < ei - 1 and not halted and not paused:
            for sym, plan in signals.get(i, []):
                if sym in positions or plan["until"] != T:
                    continue
                side = plan["side"]
                if overlay:
                    if sum(1 for q in positions.values() if q["side"] == side) >= 2:
                        continue
                    if t - last_close.get(sym, -1e18) < SAME_SIDE_WAIT:
                        continue
                if len(positions) >= MAX_POSITIONS:
                    continue
                b = bars[sym][i]
                entry = _ema_band_entry(b, plan, side, slip_mult)
                if entry is None:
                    continue
                lev, mmr = TIERS.get(sym, (5, 0.03))
                stop = plan["stop"][1] if side > 0 else plan["stop"][0]
                take = plan["take"][0] if side > 0 else plan["take"][1]
                tick = ticks[sym]
                costs = 2 * FEE * cost_mult + SLIP * slip_mult + tick / entry
                risk = (entry - stop) * side / entry + costs
                if risk <= 0 or risk >= 1 / lev - mmr:
                    continue
                if (take - entry) * side / entry <= 2 * costs:
                    continue
                times, rates = funding[sym]
                funding_at = _next_funding(times, T)
                if funding_at is None or funding_at <= T + 120:
                    continue
                eq_now = mark_equity(T) if not positions else equity
                # equity/used margin include positions added earlier in this loop
                used_margin = sum(q["margin"] + q["entry"] * q["qty"] * fee_rate
                                  for q in positions.values())
                free = min(cash, equity) - used_margin
                if free <= 0:
                    continue
                budget = min(equity * risk_pct / risk, equity * 0.5,
                             free / (1 / lev + FEE * cost_mult))
                if budget <= 0:
                    continue
                qty = budget / entry
                notional = qty * entry
                margin = notional / lev
                liq = (entry * (1 - 1 / lev) / (1 - mmr - FEE * cost_mult) if side > 0
                       else entry * (1 + 1 / lev) / (1 + mmr + FEE * cost_mult))
                positions[sym] = dict(
                    symbol=sym, side=side, entry=entry, stop=stop, take=take,
                    qty=qty, notional=notional, margin=margin, lev=lev, mmr=mmr,
                    opened=T, funding_at=funding_at, liq=liq, entry_bar=i,
                )

        max_concurrent = max(max_concurrent, len(positions))
        curve.append((T, mark_equity(T)))

    # --- 4. force-close anything still open at the last cached close ---
    last_i = ei - 1
    t_end = t0 + ei * PERIOD_SECONDS
    for sym in list(positions):
        p = positions[sym]
        c = bars[sym][last_i][4]
        exit_price = c * (1 - p["side"] * SLIP * slip_mult)
        close_position(p, exit_price, t_end, "数据结束")
        del positions[sym]
    if curve:
        curve[-1] = (t_end, cash)
    else:
        curve.append((t_end, cash))

    stats = trade_stats(trades, start, end, curve=curve, principal=principal)
    reasons = defaultdict(int)
    for tr in trades:
        reasons[tr["reason"]] += 1
    stats.update(
        strategy="B+overlay" if overlay else "B", cost_mult=cost_mult,
        overlay=overlay, halted=halted, halted_at=halted_at,
        max_concurrent=max_concurrent, exit_reasons=dict(reasons),
        ending_equity=cash, reasons=dict(reasons),
    )
    return dict(trades=trades, curve=curve, metrics=stats)


# ---------------------------------------------------------------------------
# Pre-registered low-frequency candidates: H1 breakout, H3 mean reversion (4h)
# ---------------------------------------------------------------------------
MAX_LOWFREQ_POSITIONS = 6
BREAKOUT_STOP_ATR = 2.0
BREAKOUT_EXIT_LOOKBACK = 15
BREAKOUT_MAX_BARS = 60          # 60 x 4h = 10 days, entry bar counted as bar 1
MEANREV_STOP_ATR = 2.5
MEANREV_MAX_BARS = 42           # 42 x 4h = 7 days
MEANREV_ENTRY_Z = 2.0
MEANREV_EXIT_Z = 0.5


def _atr_series(bars, period=14):
    out = [None] * len(bars)
    for i in range(period, len(bars)):
        s = 0.0
        for k in range(i - period + 1, i + 1):
            s += max(bars[k][2], bars[k - 1][4]) - min(bars[k][3], bars[k - 1][4])
        out[i] = s / period
    return out


def _zscore(closes, i):
    window = closes[i - 19:i + 1]
    mean = sum(window) / 20.0
    sd = _pstdev(window)
    if sd <= 0:
        return None
    return (closes[i] - mean) / sd


def _signal_4h(kind, i, highs, lows, closes, atr):
    if atr[i] is None or atr[i] <= 0:
        return None
    if kind == "breakout":
        if i < 30:
            return None
        hh = max(highs[i - 30:i])
        ll = min(lows[i - 30:i])
        if closes[i] > hh:
            return 1, (closes[i] - hh) / atr[i], atr[i]
        if closes[i] < ll:
            return -1, (ll - closes[i]) / atr[i], atr[i]
        return None
    z = _zscore(closes, i)
    if z is None:
        return None
    if z >= MEANREV_ENTRY_Z:
        return -1, abs(z), atr[i]
    if z <= -MEANREV_ENTRY_Z:
        return 1, abs(z), atr[i]
    return None


def run_4h_candidate(market, start, end, kind, cost_mult=1.0, principal=CAPITAL):
    """Event-driven 4h portfolio replay for H1 (breakout) or H3 (mean reversion).

    One unit of leverage at most: max six positions, each target notional =
    current equity / 6, and total entry notional <= marked equity.  No stop
    re-entry on the same close.  Stops are checked on the bar of entry (at the
    open) using that bar's low/high.  Stop exits are assumed intrabar and
    therefore pay no funding at the bar-close boundary; close exits and
    end-of-data exits pay funding for timestamps opened < F <= exit.
    """
    if kind not in ("breakout", "meanrev"):
        raise ValueError("kind must be breakout or meanrev")
    symbols = market["symbols"]
    bars = market["bars4h"]
    funding = market["funding"]
    t0 = market["start"]
    step = 14400
    si = int(round((start - t0) / step))
    ei = int(round((end - t0) / step))
    if si < 0 or ei > len(bars[symbols[0]]) or si >= ei:
        raise ValueError("invalid period for 4h bars")
    fee = FEE * cost_mult
    slip = SLIP * cost_mult
    stop_mult = BREAKOUT_STOP_ATR if kind == "breakout" else MEANREV_STOP_ATR
    max_bars = BREAKOUT_MAX_BARS if kind == "breakout" else MEANREV_MAX_BARS

    highs = {s: [b[2] for b in bars[s]] for s in symbols}
    lows = {s: [b[3] for b in bars[s]] for s in symbols}
    closes = {s: [b[4] for b in bars[s]] for s in symbols}
    atrs = {s: _atr_series(bars[s]) for s in symbols}

    cash = float(principal)
    positions = {}
    trades = []
    curve = []
    pending = []
    max_concurrent = 0

    def close_pos(p, exit_price, exit_time, reason):
        nonlocal cash
        s = p["sym"]
        times, rates = funding[s]
        fund = _funding_cost(times, rates, p["opened"], exit_time, p["notional"], p["side"])
        fees = (p["entry"] + exit_price) * p["qty"] * fee
        gross = p["side"] * (exit_price - p["entry"]) * p["qty"]
        net = gross - fees - fund
        cash += net
        trades.append(dict(symbol=s, side=p["side"], entry=p["entry"], exit=exit_price,
                           qty=p["qty"], notional=p["notional"], opened=p["opened"],
                           closed=exit_time, reason=reason, gross=gross, fees=fees,
                           funding=fund, net=net))

    def mark_equity(i, at_time, price_idx):
        eq = cash
        for s, p in positions.items():
            mark = bars[s][i][price_idx]
            times, rates = funding[s]
            fund = _funding_cost(times, rates, p["opened"], at_time, p["notional"], p["side"])
            eq += (p["side"] * (mark - p["entry"]) * p["qty"]
                   - (p["entry"] + mark) * p["qty"] * fee - fund)
        return eq

    for i in range(si, ei):
        t = t0 + i * step
        T = t + step
        exited_now = set()

        # 1. pending entries from the previous 4h close, at this bar's open
        for sym, side, atrval, _strength in pending:
            if sym in positions:
                continue
            if len(positions) >= MAX_LOWFREQ_POSITIONS:
                break
            o = bars[sym][i][1]
            eq = mark_equity(i, t, 1)
            gross = sum(p["qty"] * bars[s][i][1] for s, p in positions.items())
            target = min(eq / MAX_LOWFREQ_POSITIONS, max(0.0, eq - gross))
            if target <= 0 or eq <= 0:
                continue
            entry = o * (1 + side * slip)
            qty = target / entry
            stop = entry - side * stop_mult * atrval
            positions[sym] = dict(sym=sym, side=side, entry=entry, stop=stop, qty=qty,
                                  notional=target, opened=t, entry_bar=i)
            exited_now.discard(sym)
        max_concurrent = max(max_concurrent, len(positions))

        # 2. intrabar stops on this bar (including entries made at the open)
        for sym in list(positions):
            p = positions[sym]
            b = bars[sym][i]
            o, h, l, c = b[1], b[2], b[3], b[4]
            if p["side"] == 1 and l <= p["stop"]:
                ref = o if o <= p["stop"] else p["stop"]
                exit_price = ref * (1 - slip)
                close_pos(p, exit_price, t, "止损")
                del positions[sym]
                exited_now.add(sym)
            elif p["side"] == -1 and h >= p["stop"]:
                ref = o if o >= p["stop"] else p["stop"]
                exit_price = ref * (1 + slip)
                close_pos(p, exit_price, t, "止损")
                del positions[sym]
                exited_now.add(sym)

        # 3. close-based exits
        for sym in list(positions):
            p = positions[sym]
            b = bars[sym][i]
            c = b[4]
            side = p["side"]
            reason = None
            if kind == "breakout":
                if i >= BREAKOUT_EXIT_LOOKBACK:
                    prior_low = min(lows[sym][i - BREAKOUT_EXIT_LOOKBACK:i])
                    prior_high = max(highs[sym][i - BREAKOUT_EXIT_LOOKBACK:i])
                    if side == 1 and c < prior_low:
                        reason = "通道离场"
                    elif side == -1 and c > prior_high:
                        reason = "通道离场"
                if reason is None and i - p["entry_bar"] >= max_bars - 1:
                    reason = "时间止损"
            else:
                z = _zscore(closes[sym], i)
                if z is not None and abs(z) <= MEANREV_EXIT_Z:
                    reason = "均值回归离场"
                elif i - p["entry_bar"] >= max_bars - 1:
                    reason = "时间止损"
            if reason:
                exit_price = c * (1 - side * slip)
                close_pos(p, exit_price, T, reason)
                del positions[sym]
                exited_now.add(sym)

        curve.append((T, mark_equity(i, T, 4)))

        # 4. signals at this close, for the next 4h open
        if i < ei - 1:
            candidates = []
            for sym in symbols:
                if sym in positions or sym in exited_now:
                    continue
                sig = _signal_4h(kind, i, highs[sym], lows[sym], closes[sym], atrs[sym])
                if sig is not None:
                    side, strength, atrval = sig
                    candidates.append((sym, side, atrval, strength))
            candidates.sort(key=lambda x: (-x[3], x[0]))
            pending = candidates

    # 5. close remaining at the final cached close
    last_i = ei - 1
    t_end = t0 + ei * step
    for sym in list(positions):
        p = positions[sym]
        exit_price = bars[sym][last_i][4] * (1 - p["side"] * slip)
        close_pos(p, exit_price, t_end, "数据结束")
        del positions[sym]
    if curve:
        curve[-1] = (t_end, cash)
    else:
        curve.append((t_end, cash))

    stats = trade_stats(trades, start, end, curve=curve, principal=principal)
    reasons = defaultdict(int)
    for tr in trades:
        reasons[tr["reason"]] += 1
    stats.update(strategy=kind, cost_mult=cost_mult, max_concurrent=max_concurrent,
                 exit_reasons=dict(reasons), ending_equity=cash)
    return dict(trades=trades, curve=curve, metrics=stats)


# ---------------------------------------------------------------------------
# Pre-registered H2: cross-sectional 7-day momentum, weekly Monday rebalance
# ---------------------------------------------------------------------------
def run_xs_momentum(market, start, end, cost_mult=1.0, principal=CAPITAL):
    """Weekly long top-3 / short bottom-3 by trailing 7d (168h) return, 1h bars.

    Equal weight: each leg targets equity/6 at the rebalance open, gross 1x.
    Rebalance every Monday 00:00 UTC with >=168h history; hold one week.  All
    positions are closed/reopened at the Monday open; costs are charged on
    turnover (every close and every open).  Funding is charged for
    opened < F <= exit; an exit at the exact Monday 00:00 funding boundary
    includes that funding timestamp (conservative/symmetric by rate sign).
    """
    symbols = market["symbols"]
    bars = market["bars1h"]
    funding = market["funding"]
    t0 = market["start"]
    si = int(round((start - t0) / HOUR))
    ei = int(round((end - t0) / HOUR))
    if si < 0 or ei > len(bars[symbols[0]]) or si >= ei:
        raise ValueError("invalid period for 1h bars")
    fee = FEE * cost_mult
    slip = SLIP * cost_mult
    cash = float(principal)
    positions = {}
    trades = []
    curve = []
    rebalances = []

    def close_pos(p, exit_price, exit_time, reason):
        nonlocal cash
        s = p["sym"]
        times, rates = funding[s]
        fund = _funding_cost(times, rates, p["opened"], exit_time, p["notional"], p["side"])
        fees = (p["entry"] + exit_price) * p["qty"] * fee
        gross = p["side"] * (exit_price - p["entry"]) * p["qty"]
        net = gross - fees - fund
        cash += net
        trades.append(dict(symbol=s, side=p["side"], entry=p["entry"], exit=exit_price,
                           qty=p["qty"], notional=p["notional"], opened=p["opened"],
                           closed=exit_time, reason=reason, gross=gross, fees=fees,
                           funding=fund, net=net))

    for j in range(si, ei):
        t = t0 + j * HOUR
        T = t + HOUR
        is_monday = (t % DAY == 0
                     and datetime.fromtimestamp(t, timezone.utc).weekday() == 0
                     and j >= 169)
        if is_monday:
            for sym in list(positions):
                p = positions.pop(sym)
                exit_price = bars[sym][j][1] * (1 - p["side"] * slip)
                close_pos(p, exit_price, t, "周调仓")
            equity = cash
            if equity > 0:
                rets = {}
                for sym in symbols:
                    c_now = bars[sym][j - 1][4]
                    c_then = bars[sym][j - 169][4]
                    rets[sym] = c_now / c_then - 1.0
                ranked = sorted(symbols, key=lambda s: (-rets[s], s))
                longs = ranked[:3]
                shorts = ranked[-3:]
                target = equity / 6.0
                for sym in longs + shorts:
                    side = 1 if sym in longs else -1
                    entry = bars[sym][j][1] * (1 + side * slip)
                    qty = target / entry
                    positions[sym] = dict(sym=sym, side=side, entry=entry, qty=qty,
                                          notional=target, opened=t, entry_bar=j)
                rebalances.append(dict(
                    t=t, longs=longs, shorts=shorts, equity=equity,
                    returns={s: rets[s] for s in longs + shorts},
                ))
        equity = cash
        for s, p in positions.items():
            mark = bars[s][j][4]
            times, rates = funding[s]
            fund = _funding_cost(times, rates, p["opened"], T, p["notional"], p["side"])
            equity += (p["side"] * (mark - p["entry"]) * p["qty"]
                       - (p["entry"] + mark) * p["qty"] * fee - fund)
        curve.append((T, equity))

    last_i = ei - 1
    t_end = t0 + ei * HOUR
    for sym in list(positions):
        p = positions.pop(sym)
        exit_price = bars[sym][last_i][4] * (1 - p["side"] * slip)
        close_pos(p, exit_price, t_end, "数据结束")
    if curve:
        curve[-1] = (t_end, cash)
    else:
        curve.append((t_end, cash))

    # Weekly episode returns (net PnL of the 6 legs / equity at rebalance open).
    episode_returns = []
    for rb in rebalances:
        group = [tr for tr in trades if tr["opened"] == rb["t"]]
        episode_returns.append(sum(tr["net"] for tr in group) / rb["equity"]
                               if rb["equity"] else None)
    stats = trade_stats(trades, start, end, curve=curve, principal=principal)
    reasons = defaultdict(int)
    for tr in trades:
        reasons[tr["reason"]] += 1
    stats.update(strategy="xs_momentum", cost_mult=cost_mult,
                 rebalances=len(rebalances), episode_returns=episode_returns,
                 exit_reasons=dict(reasons), ending_equity=cash)
    return dict(trades=trades, curve=curve, metrics=stats, rebalances=rebalances,
                episode_returns=episode_returns)


# ---------------------------------------------------------------------------
# Orchestration, gates and CLI
# ---------------------------------------------------------------------------
STRATEGY_LABELS = {
    "B": "B 基线：当前 5m EMA（0.5% 风险、20% 本金停机）",
    "B+overlay": "B+overlay：基线 + V4 式保守 overlay",
    "H1": "H1 4h Donchian 30/15 突破趋势",
    "H2": "H2 跨截面 7 天动量（周频多3空3）",
    "H3": "H3 4h 布林 z≥2 均值回归",
}


def _enrich_run(result, period, strategy, cost_mult, start, end, *, token_budget,
                runtime_cost, safety_multiple, tax_reserve_rate):
    m = dict(result["metrics"])
    m.pop("strategy", None)
    m.pop("cost_mult", None)
    cov = coverage_metrics(m["net"], m["days"], token_budget, runtime_cost,
                           safety_multiple, tax_reserve_rate)
    cov_tax = coverage_metrics(m["net"], m["days"], token_budget, runtime_cost,
                               safety_multiple, EXAMPLE_TAX_SENSITIVITY)
    daily = daily_pnl(result["trades"], start, end)
    bb = block_bootstrap(daily, block=5)
    nets = sorted((float(t["net"]) for t in result["trades"]), reverse=True)
    top3 = sum(nets[:3])
    out = dict(
        period=period, strategy=strategy, label=STRATEGY_LABELS[strategy],
        cost_mult=cost_mult, **m,
        coverage=cov, coverage_tax20_sensitivity=cov_tax,
        bootstrap=bb,
        top3_profit=top3,
        net_excluding_top3=float(m["net"]) - top3,
        top3_share_of_positive=(top3 / sum(x for x in nets if x > 0)
                                if sum(x for x in nets if x > 0) > 0 else None),
        best_trade=max(nets) if nets else None,
        worst_trade=min(nets) if nets else None,
    )
    if strategy == "H2":
        out["episode_returns"] = result.get("episode_returns", [])
        out["rebalances"] = result.get("rebalances", [])
    return out


def evaluate_gates(dev_2x, val_2x):
    """Pre-registered launch gates.  All inputs are enriched 2x-cost runs."""
    gates = {
        "dev_2x_net_positive": bool(dev_2x["net"] > 0),
        "val_2x_net_positive": bool(val_2x["net"] > 0),
        "val_2x_coverage_ge_safety": bool(val_2x["coverage"]["coverage_pass"]),
        "val_trades_ge_20": bool(val_2x["trades"] >= 20),
        "val_independent_batches_ge_10": bool(val_2x["independent_batches"] >= 10),
        "val_2x_bootstrap_p05_positive": bool(
            val_2x["bootstrap"] is not None and val_2x["bootstrap"]["p05"] > 0),
    }
    return dict(passed=all(gates.values()), gates=gates,
                failed=[k for k, v in gates.items() if not v])


def _legacy_summary(legacy):
    trades = legacy.get("trades", [])
    trial = legacy.get("trial") or {}
    if not legacy.get("available") or not trades:
        return dict(available=False, read_error=legacy.get("read_error"),
                    path=legacy.get("path"), trades=0)
    nets = [float(t["net"]) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    reasons = defaultdict(int)
    reason_net = defaultdict(float)
    for t in trades:
        reasons[t["reason"]] += 1
        reason_net[t["reason"]] += float(t["net"])
    start = int(trial.get("start", min(t["opened"] for t in trades)))
    return dict(
        available=True, path=legacy.get("path"), trades=len(trades),
        start=start, end=start + 72 * HOUR,
        net=math.fsum(nets), fees=math.fsum(float(t.get("fees") or 0.0) for t in trades),
        funding=math.fsum(float(t.get("funding") or 0.0) for t in trades),
        return_pct=math.fsum(nets) / CAPITAL * 100,
        wins=len(wins), losses=len(losses),
        win_rate=len(wins) / len(nets) if nets else None,
        profit_factor=(sum(wins) / abs(sum(losses))) if losses else None,
        avg_win=sum(wins) / len(wins) if wins else None,
        avg_loss=sum(losses) / len(losses) if losses else None,
        exit_reasons=dict(reasons), exit_reason_net={k: round(v, 4) for k, v in reason_net.items()},
        official_max_dd=trial.get("max_dd"), official_peak=trial.get("peak"),
        gaps=trial.get("gaps"), skips=legacy.get("skips"),
        liquidations=sum(1 for t in trades if t.get("reason") == "模拟强平"),
        unverified=sum(1 for t in trades if "费用待核" in (t.get("reason") or "")),
        first_open=min(float(t["opened"]) for t in trades),
        last_close=max(float(t["closed"]) for t in trades),
    )


def run_research(market=None, *, cache_dir=None, db_path=None,
                 token_budget=DEFAULT_TOKEN_BUDGET,
                 runtime_cost=DEFAULT_RUNTIME_COST,
                 safety_multiple=DEFAULT_SAFETY_MULTIPLE,
                 tax_reserve_rate=DEFAULT_TAX_RESERVE_RATE,
                 signals=None, include_legacy=True):
    """Run every pre-registered comparison and return a JSON-serialisable dict."""
    if safety_multiple < 1.5:
        raise ValueError("safety_multiple 不应低于预注册硬下限 1.5")
    if token_budget < 0 or runtime_cost < 0 or tax_reserve_rate < 0:
        raise ValueError("budget/cost/tax parameters must be non-negative")
    if market is None:
        market = load_market(cache_dir)
    if signals is None:
        signals = precompute_ema_signals(market)

    runs = {p: {} for p in SPLITS}
    for period, (start, end) in SPLITS.items():
        for strategy in ("B", "B+overlay", "H1", "H2", "H3"):
            runs[period][strategy] = {}
            for cost_mult in (1.0, 2.0):
                if strategy in ("B", "B+overlay"):
                    raw = run_ema_backtest(market, signals, start, end,
                                           overlay=(strategy == "B+overlay"),
                                           cost_mult=cost_mult)
                elif strategy == "H1":
                    raw = run_4h_candidate(market, start, end, "breakout", cost_mult=cost_mult)
                elif strategy == "H2":
                    raw = run_xs_momentum(market, start, end, cost_mult=cost_mult)
                else:
                    raw = run_4h_candidate(market, start, end, "meanrev", cost_mult=cost_mult)
                runs[period][strategy][f"{cost_mult:.1f}"] = _enrich_run(
                    raw, period, strategy, cost_mult, start, end,
                    token_budget=token_budget, runtime_cost=runtime_cost,
                    safety_multiple=safety_multiple, tax_reserve_rate=tax_reserve_rate,
                )

    decisions = {}
    for strategy in ("B", "B+overlay", "H1", "H2", "H3"):
        decisions[strategy] = evaluate_gates(
            runs["dev"][strategy]["2.0"], runs["val"][strategy]["2.0"])

    legacy = load_legacy_trades(db_path)
    overlay_results = replay_legacy_overlays(legacy["trades"]) if legacy.get("available") else []
    dq = data_quality_report(market)
    sensitivity = run_data_quality_sensitivity(
        market, signals, token_budget=token_budget, runtime_cost=runtime_cost,
        safety_multiple=safety_multiple, tax_reserve_rate=tax_reserve_rate)
    result = dict(
        meta=dict(
            generated_at=utc_text(datetime.now(timezone.utc).timestamp(), "%Y-%m-%d %H:%M UTC"),
            preregistered_at="2026-12-24 03:32 UTC",
            symbols=market["symbols"], n_symbols=len(market["symbols"]),
            bars_5m=market["n"], bars_1h=len(market["bars1h"][market["symbols"][0]]),
            bars_4h=len(market["bars4h"][market["symbols"][0]]),
            data_start=utc_text(market["start"]), data_end=utc_text(market["end"]),
            splits={k: [utc_text(a), utc_text(b)] for k, (a, b) in SPLITS.items()},
            fee_bps=FEE * 10000, slip_bps=SLIP * 10000,
            token_budget=token_budget, runtime_cost=runtime_cost,
            safety_multiple=safety_multiple, tax_reserve_rate=tax_reserve_rate,
            example_tax_sensitivity=EXAMPLE_TAX_SENSITIVITY,
            token_budget_is_assumption=True,
            max_positions_lowfreq=MAX_LOWFREQ_POSITIONS,
            cache_dir=market.get("cache_dir"), db_path=str(db_path or DEFAULT_LEGACY_DB),
        ),
        runs=runs,
        decisions=decisions,
        legacy=dict(summary=_legacy_summary(legacy), overlays=overlay_results),
        data_quality=dq,
        sensitivity=sensitivity,
        data_checks=dict(
            funding_points={s: market["funding_points"][s] for s in market["symbols"]},
            all_bars_complete=True,
        ),
    )
    return result


def _fmt(x, nd=2):
    if x is None:
        return "—"
    return f"{x:,.{nd}f}"


def _pct(x, nd=1):
    return "—" if x is None else f"{x*100:.{nd}f}%"


def summary_text(res):
    meta = res["meta"]
    lines = []
    lines.append("V17 strategy lab — pre-registered historical bar replay")
    lines.append(f"generated {meta['generated_at']} | {meta['n_symbols']} symbols | "
                 f"{meta['bars_5m']} x 5m | {meta['bars_1h']} x 1h | {meta['bars_4h']} x 4h")
    lines.append(f"data {meta['data_start']} -> {meta['data_end']} UTC | "
                 f"dev {meta['splits']['dev'][0]} -> {meta['splits']['dev'][1]} | "
                 f"val {meta['splits']['val'][0]} -> {meta['splits']['val'][1]}")
    lines.append(f"cost: fee {meta['fee_bps']:.0f}bp + slip {meta['slip_bps']:.0f}bp per side; "
                 f"2x = doubled. token budget ASSUMPTION {meta['token_budget']:.2f} USDT/day "
                 f"+ runtime {meta['runtime_cost']:.2f}, safety x{meta['safety_multiple']:.2f}, "
                 f"tax reserve {meta['tax_reserve_rate']*100:.0f}% (not a real bill/tax rate)")
    lines.append("")
    lines.append("=== Legacy 72h ledger (read-only) ===")
    ls = res["legacy"]["summary"]
    if ls.get("available"):
        lines.append(f"trades {ls['trades']} net {ls['net']:.2f} ({ls['return_pct']:.2f}%) "
                     f"fees {ls['fees']:.2f} funding {ls['funding']:.2f} "
                     f"official maxDD {_pct(ls.get('official_max_dd'))} gaps {ls.get('gaps')}")
        lines.append("overlay replay (POST-HOC, not OOS):")
        for o in res["legacy"]["overlays"]:
            lines.append(f"  {o['key']:13s} trades {o['trades']:3d} rej {o['rejected']:3d} "
                         f"net {o['net']:8.2f} ({o['return_pct']:6.2f}%) fees {o['fees']:6.2f} "
                         f"realizedDD {_pct(o['max_dd_realized'])} halted={o['halted']}")
    else:
        lines.append(f"legacy ledger unavailable: {ls.get('read_error')}")
    lines.append("")
    for period in ("dev", "val"):
        lines.append(f"=== {period.upper()} ({meta['splits'][period][0]} -> {meta['splits'][period][1]}) ===")
        lines.append(f"{'strategy':10s} {'cost':>4s} {'trades':>6s} {'batches':>7s} {'net':>9s} "
                     f"{'ret%':>7s} {'fees':>7s} {'fund':>6s} {'maxDD':>6s} {'win%':>6s} "
                     f"{'PF':>5s} {'dailyNet':>8s} {'cov@budget':>10s} {'2xBootP05':>9s} {'exTop3':>8s}")
        for strategy in ("B", "B+overlay", "H1", "H2", "H3"):
            for cost in ("1.0", "2.0"):
                r = res["runs"][period][strategy][cost]
                cov = r["coverage"]["coverage_multiple"]
                lines.append(
                    f"{strategy:10s} {cost:>4s} {r['trades']:>6d} {r['independent_batches']:>7d} "
                    f"{r['net']:>9.2f} {r['return_pct']:>7.2f} {r['fees']:>7.2f} "
                    f"{r['funding']:>6.2f} {_pct(r['max_dd']):>6s} {_pct(r['win_rate']):>6s} "
                    f"{_fmt(r['profit_factor']):>5s} {_fmt(r['daily_net']):>8s} "
                    f"{_fmt(cov):>10s} {_fmt(r['bootstrap']['p05']):>9s} {_fmt(r['net_excluding_top3']):>8s}"
                )
        lines.append("")
    dq = res.get("data_quality", {})
    if dq.get("split_like"):
        lines.append("=== Data quality flags (post-hoc; cache is not adjusted for corporate actions) ===")
        for x in dq["split_like"]:
            lines.append(f"  split-like reset: {x['symbol']} {x['at']} {x['from_price']:.2f} -> "
                         f"{x['to_price']:.2f} ratio {x['ratio']:.4f} (~{x['estimated_split_ratio']}:1), "
                         f"zero-volume bars before={x['zero_volume_bars_before']}, "
                         f"at/after={x['zero_volume_bars_at_and_after']}")
        lines.append("  zero-volume 5m bars present for: " + ", ".join(dq.get("zero_volume_symbols", [])))
        lines.append("")
    if res.get("sensitivity"):
        lines.append("=== Post-hoc data-quality sensitivity (2x cost, same rules; NOT used for selection) ===")
        lines.append(f"{'subset':12s} {'period':5s} {'strategy':10s} {'net':>9s} {'dailyNet':>8s} "
                     f"{'trades':>6s} {'batches':>7s} {'maxDD':>6s} {'bootP05':>8s} {'exTop3':>8s} {'cov':>6s}")
        for label, periods in res["sensitivity"].items():
            for period, strategies in periods.items():
                for strategy, r in strategies.items():
                    lines.append(f"{label:12s} {period:5s} {strategy:10s} {r['net']:>9.2f} "
                                 f"{r['daily_net']:>8.2f} {r['trades']:>6d} {r['independent_batches']:>7d} "
                                 f"{_pct(r['max_dd']):>6s} {r['bootstrap_p05']:>8.2f} "
                                 f"{r['net_excluding_top3']:>8.2f} {_fmt(r['coverage_multiple']):>6s}")
        lines.append("")
    lines.append("=== Launch gates (all on 2x-cost validation; coverage on 2x net) ===")
    for strategy in ("B", "B+overlay", "H1", "H2", "H3"):
        d = res["decisions"][strategy]
        lines.append(f"{strategy:10s} passed={d['passed']} failed={d['failed']}")
    passed = [s for s, d in res["decisions"].items() if d["passed"]]
    lines.append("")
    if passed:
        lines.append("Candidates passing all pre-registered gates: " + ", ".join(passed))
    else:
        lines.append("No pre-registered candidate passed all gates: NO evidence of a positive-expectancy "
                     "strategy that covers the configured token budget.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="V17 strategy lab: legacy 72h risk overlay replay + pre-registered low-frequency bar replays. "
                    "Read-only cache; never places orders; token budget is an explicit assumption.")
    parser.add_argument("--cache", default=None, help="okx-v3 cache dir (default: local BTCSignal data, read-only)")
    parser.add_argument("--db", default=None, help="legacy okx72 sqlite path (opened read-only)")
    parser.add_argument("--token-budget", type=float, default=DEFAULT_TOKEN_BUDGET,
                        help="ASSUMPTION: daily token spend in USDT (default 1.0; not the user's actual bill)")
    parser.add_argument("--runtime-cost", type=float, default=DEFAULT_RUNTIME_COST,
                        help="ASSUMPTION: daily runtime/VPS cost in USDT (default 0.0)")
    parser.add_argument("--safety-multiple", type=float, default=DEFAULT_SAFETY_MULTIPLE,
                        help="required net/cost coverage multiple (default 2.0; hard floor 1.5)")
    parser.add_argument("--tax-reserve-rate", type=float, default=DEFAULT_TAX_RESERVE_RATE,
                        help="reserve rate on positive net (default 0.0, not an actual tax rate)")
    parser.add_argument("--json", action="store_true", help="print JSON results")
    parser.add_argument("--output-json", default=None, help="write JSON results to this path (optional)")
    args = parser.parse_args(argv)
    result = run_research(cache_dir=args.cache, db_path=args.db,
                          token_budget=args.token_budget, runtime_cost=args.runtime_cost,
                          safety_multiple=args.safety_multiple,
                          tax_reserve_rate=args.tax_reserve_rate)
    if args.output_json:
        Path(args.output_json).write_text(json.dumps(result, ensure_ascii=False, indent=1))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(summary_text(result))
    return 0



# ---------------------------------------------------------------------------
# Post-hoc data-quality diagnostics and sensitivity (NOT used to select rules)
# ---------------------------------------------------------------------------
def data_quality_report(market):
    """Flag stale/zero-volume bars and split-like single-bar price resets.

    The 2026-11-20 SNDK 733.93 -> 91.74 (ratio 8.0001, after a run of zero-
    volume flat 5m bars) is an unadjusted 8:1 split-like reset in the cache.
    Returns a JSON-serialisable dict.
    """
    rows = []
    large = []
    split_like = []
    for sym in market["symbols"]:
        s = market["bars"][sym]
        zero = [b[5] == 0 for b in s]
        max_run = 0
        cur = 0
        for z in zero:
            cur = cur + 1 if z else 0
            max_run = max(max_run, cur)
        best = (0.0, 0, 0.0, 0.0)
        for i in range(1, len(s)):
            move = s[i][4] / s[i - 1][4] - 1.0
            if abs(move) > abs(best[0]):
                best = (move, i, s[i - 1][4], s[i][4])
        move, idx, prev, now = best
        row = dict(symbol=sym, zero_volume_bars=sum(zero), max_zero_run=max_run,
                   max_abs_5m_move=abs(move), max_move_at=utc_text(s[idx][0]),
                   max_move_from=prev, max_move_to=now)
        rows.append(row)
        if abs(move) >= 0.15:
            large.append(row)
        ratio = max(prev, now) / min(prev, now) if min(prev, now) > 0 else 0.0
        nearest = round(ratio)
        if abs(move) >= 0.15 and nearest >= 2 and abs(ratio - nearest) / nearest <= 0.005:
            before = 0
            k = idx - 1
            while k >= 0 and zero[k]:
                before += 1
                k -= 1
            after = 0
            k = idx
            while k < len(s) and zero[k]:
                after += 1
                k += 1
            entry = dict(symbol=sym, at=utc_text(s[idx][0]), from_price=prev,
                         to_price=now, ratio=ratio, estimated_split_ratio=nearest,
                         zero_volume_bars_before=before, zero_volume_bars_at_and_after=after,
                         max_zero_run=max_run)
            split_like.append(entry)
            row["split_like"] = entry
    return dict(symbols=rows, large_moves=large,
                split_like=split_like,
                zero_volume_symbols=[r["symbol"] for r in rows if r["zero_volume_bars"] > 0])


def run_data_quality_sensitivity(market, signals, *, token_budget=DEFAULT_TOKEN_BUDGET,
                                 runtime_cost=DEFAULT_RUNTIME_COST,
                                 safety_multiple=DEFAULT_SAFETY_MULTIPLE,
                                 tax_reserve_rate=DEFAULT_TAX_RESERVE_RATE):
    """Re-run the same fixed rules at 2x cost after removing SNDK / all stocks.

    Clearly post-hoc and only a data-integrity robustness check: it is not used
    to choose a candidate and does not replace the pre-registered raw-cache test.
    """
    sets = {
        "ex_sndk": [s for s in market["symbols"] if s != "SNDK"],
        "crypto_only": [s for s in market["symbols"] if s in COINS],
    }
    out = {}
    for label, subs in sets.items():
        sub_market = dict(market, symbols=list(subs))
        sub_signals = {i: [(s, p) for s, p in plans if s in subs]
                       for i, plans in signals.items()}
        sub_signals = {i: v for i, v in sub_signals.items() if v}
        out[label] = {}
        for period, (start, end) in SPLITS.items():
            out[label][period] = {}
            for strategy in ("B", "B+overlay", "H1", "H2", "H3"):
                if strategy in ("B", "B+overlay"):
                    raw = run_ema_backtest(sub_market, sub_signals, start, end,
                                           overlay=(strategy == "B+overlay"), cost_mult=2.0)
                elif strategy == "H1":
                    raw = run_4h_candidate(sub_market, start, end, "breakout", cost_mult=2.0)
                elif strategy == "H2":
                    raw = run_xs_momentum(sub_market, start, end, cost_mult=2.0)
                else:
                    raw = run_4h_candidate(sub_market, start, end, "meanrev", cost_mult=2.0)
                m = raw["metrics"]
                nets = sorted((float(t["net"]) for t in raw["trades"]), reverse=True)
                bb = block_bootstrap(daily_pnl(raw["trades"], start, end), block=5)
                cov = coverage_metrics(m["net"], m["days"], token_budget, runtime_cost,
                                       safety_multiple, tax_reserve_rate)
                out[label][period][strategy] = dict(
                    net=m["net"], daily_net=m["daily_net"], trades=m["trades"],
                    independent_batches=m["independent_batches"],
                    max_dd=m["max_dd"], win_rate=m["win_rate"],
                    bootstrap_p05=bb["p05"], bootstrap_p_le_zero=bb["p_le_zero"],
                    net_excluding_top3=m["net"] - sum(nets[:3]),
                    coverage_multiple=cov["coverage_multiple"],
                    coverage_pass=cov["coverage_pass"],
                    symbols=len(subs), cost_mult=2.0,
                )
    return out

if __name__ == "__main__":
    sys.exit(main())
