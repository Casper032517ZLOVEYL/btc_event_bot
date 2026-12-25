"""V18 low-frequency candidates: pre-registered, read-only bar replay.

Frozen boundary: ``btc_event_bot/OKX_V18_PLAN.md`` (2026-12-24, before any V18
PnL).  Research only: no network, no credentials, no database/ledger writes;
the only input is the local read-only ``okx-v3`` cache (5m bars + 8h funding).

Run from the workspace root::

    python3 -m btc_event_bot.v18_lowfreq              # text summary
    python3 -m btc_event_bot.v18_lowfreq --json       # full reproducible result
    python3 -m unittest btc_event_bot.test_v18_lowfreq

All three candidates and every pre-registered gate are reported; no parameter
search is performed.  Any number is a historical bar-replay estimate, not a
promise of live returns.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

# Frozen pre-registered constants (do not tune on results).
HOUR = 3600
DAY = 86400
M5 = 300
PRINCIPAL = 1000.0
FEE_BASE = 0.0005          # 5 bp fee per side at base cost
SLIP_BASE = 0.0001         # 1 bp adverse slippage per side at base cost
STRESS_MULT = 2.0          # primary: 10 bp fee + 2 bp slippage per side
MAX_POSITIONS = 6
ATR_PERIOD = 14
STOP_ATR = 2.0             # hard stop = 2 x ATR14(1h) from entry
TRAIL_ATR = 2.0            # trailing distance = 2 x ATR14(1h)
TRAIL_ACTIVATE_ATR = 1.0   # trailing activates after +1 x ATR favorable move
TURTLE_ENTRY = 55
TURTLE_EXIT = 20
VOL_ATR_MULT = 2.0
ST_PERIOD = 10
ST_MULT = 3.0
ADX_PERIOD = 14
ADX_THRESHOLD = 20.0

TURTLE = "V18-Turtle-1h"
VOL = "V18-Vol-1h"
SUPERTREND = "V18-Supertrend-ADX-1h"
CANDIDATES = (TURTLE, VOL, SUPERTREND)
CANDIDATE_LABELS = {TURTLE: "Turtle 1h（55/20 通道）",
                    VOL: "VolatilitySystem 1h（3h ATR14×2）",
                    SUPERTREND: "Supertrend(10,3)+ADX14>20"}
# 12 crypto USDT perpetuals only.  Stocks wait for the SNDK 8:1 reset and the
# zero-volume stock-candle repair; they are excluded from V18 entirely.
SYMBOLS = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "LINK",
           "AVAX", "SUI", "LTC", "TRX")
STOCK_SYMBOLS = ("AAPL", "AMD", "GOOGL", "INTC", "MU", "NVDA", "ORCL",
                 "SNDK", "SOXL", "TSLA")
DATA_START = 1789603200     # 2026-09-17 00:00 UTC
DEV_END = 1794787200        # 2026-11-16 00:00 UTC
VAL_END = 1797811200        # 2026-12-21 00:00 UTC (last 5m bar 12-20 23:55)
SPLITS = {"dev": (DATA_START, DEV_END), "val": (DEV_END, VAL_END)}
BOOTSTRAP_REPS = 5000
BOOTSTRAP_BLOCK = 5
BOOTSTRAP_SEED = 18
DSR_TRIALS = 3
TIME_BLOCKS = 5
DEFAULT_CACHE_DIR = Path(os.environ.get(
    "BTC_OKX_V3_CACHE",
    str(Path.home() / "Library/Application Support/BTCSignal/data/okx-v3"))).expanduser()


def utc_text(ts, fmt="%Y-%m-%d %H:%M"):
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime(fmt)


def utc_ts(text):
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


# ---------------------------------------------------------------------------
# Read-only cache loading and data quality
# ---------------------------------------------------------------------------
def resample(bars, seconds):
    """Aggregate chronological ``(t, o, h, l, c, v)`` bars into UTC buckets (no fill)."""
    out, cur = [], None
    for b in bars:
        bucket = int(b[0]) - int(b[0]) % seconds
        if cur is None or bucket != cur[0]:
            if cur is not None:
                out.append(tuple(cur))
            cur = [bucket, b[1], b[2], b[3], b[4], b[5]]
        else:
            cur[2] = max(cur[2], b[2])
            cur[3] = min(cur[3], b[3])
            cur[4] = b[4]
            cur[5] += b[5]
    if cur is not None:
        out.append(tuple(cur))
    return out


def _validate_grid(bars, step, label):
    if not bars:
        raise ValueError(f"空 K 线序列: {label}")
    for i, b in enumerate(bars):
        if b[0] != bars[0][0] + i * step:
            raise ValueError(f"时间网格缺口/错位: {label} index {i} ({utc_text(b[0])})")
    return bars


def _read_cache(cache, wanted, *, strict=True):
    """Merge ``bars-*/<SYM>.json`` chunks by timestamp; identical duplicates merge."""
    dirs = sorted(p for p in cache.iterdir() if p.is_dir() and p.name.startswith("bars-"))
    if not dirs:
        raise FileNotFoundError(f"缓存目录没有 bars-*: {cache}")
    raw, stats = defaultdict(dict), {"files": 0, "duplicate_rows": 0, "conflicts": 0}
    for d in dirs:
        for f in sorted(d.glob("*.json")):
            sym = f.stem
            if sym not in wanted:
                continue
            rows = json.loads(f.read_text())
            stats["files"] += 1
            for r in rows:
                if not isinstance(r, list) or len(r) < 5:
                    if strict:
                        raise ValueError(f"畸形 K 线行: {f}")
                    continue
                row = (int(r[0]),) + tuple(float(x) for x in r[1:6])
                if len(row) < 6:
                    row += (0.0,)
                old = raw[sym].get(row[0])
                if old is not None:
                    stats["duplicate_rows"] += 1
                    if old != row:
                        stats["conflicts"] += 1
                        if strict:
                            raise ValueError(f"重叠块冲突: {sym} {utc_text(row[0])} {old} != {row}")
                raw[sym][row[0]] = row
    return raw, stats


def _funding_series(cache, wanted, t0, t1):
    raw = defaultdict(dict)
    for d in sorted(p for p in cache.iterdir() if p.is_dir() and p.name.startswith("bars-")):
        ff = d / "funding.json"
        if ff.exists():
            for sym, rows in json.loads(ff.read_text()).items():
                if sym in wanted:
                    for ts, rate in rows.items():
                        raw[sym][int(ts)] = float(rate)
    expected = list(range(t0 + 28800, t1 + 1, 28800))
    out = {}
    for sym in wanted:
        series = sorted(raw.get(sym, {}).items())
        have = {t for t, _ in series}
        missing = [t for t in expected if t not in have]
        if missing:
            raise ValueError(f"资金费缺口/未补: {sym} 缺 {len(missing)} 个 8h 点")
        out[sym] = (tuple(t for t, _ in series), tuple(r for _, r in series))
    return out


def load_market(cache_dir=None):
    """Load the 12-crypto cache read-only, resample 1h/3h, validate completeness."""
    cache = Path(cache_dir or DEFAULT_CACHE_DIR).expanduser()
    if not cache.is_dir():
        raise FileNotFoundError(f"缓存目录不存在: {cache}")
    raw, stats = _read_cache(cache, set(SYMBOLS), strict=True)
    missing = [s for s in SYMBOLS if s not in raw]
    if missing:
        raise ValueError(f"缓存缺少预注册标的: {missing}")
    firsts = {s: min(raw[s]) for s in SYMBOLS}
    lasts = {s: max(raw[s]) for s in SYMBOLS}
    if len(set(firsts.values())) != 1 or len(set(lasts.values())) != 1:
        raise ValueError("各标的时间范围不一致")
    t0, t1 = min(firsts.values()), max(lasts.values()) + M5
    n5 = (t1 - t0) // M5
    bars5, quality = {}, {"zero_volume_5m": {}, "max_5m_abs_return_pct": {}}
    for sym in SYMBOLS:
        series = [raw[sym][t] for t in sorted(raw[sym])]
        if len(series) != n5:
            raise ValueError(f"5m 缺口/多行: {sym} {len(series)} != {n5}（不补数据）")
        _validate_grid(series, M5, f"5m {sym}")
        for b in series:
            _, o, h, l, c, v = b
            if not (h >= max(o, c) and l <= min(o, c) and l > 0 and v >= 0
                    and all(math.isfinite(x) for x in b[1:])):
                raise ValueError(f"非法 OHLCV: {sym} {utc_text(b[0])}")
        zero = sum(1 for b in series if b[5] == 0)
        if zero:
            quality["zero_volume_5m"][sym] = zero
        quality["max_5m_abs_return_pct"][sym] = round(max(
            abs(series[i][4] / series[i - 1][4] - 1.0) for i in range(1, len(series))) * 100.0, 3)
        bars5[sym] = series
    bars1h, bars3h = {}, {}
    for sym in SYMBOLS:
        h = _validate_grid(resample(bars5[sym], HOUR), HOUR, f"1h {sym}")
        b3 = _validate_grid(resample(bars5[sym], 3 * HOUR), 3 * HOUR, f"3h {sym}")
        if h[0][0] != t0 or h[-1][0] + HOUR != t1 or b3[0][0] != t0 or b3[-1][0] + 3 * HOUR != t1:
            raise ValueError(f"聚合范围异常: {sym}")
        bars1h[sym], bars3h[sym] = h, b3
    funding = _funding_series(cache, SYMBOLS, t0, t1)
    quality.update(data_start=t0, data_end=t1, bars_5m_per_symbol=n5,
                   bars_1h_per_symbol=len(bars1h[SYMBOLS[0]]),
                   bars_3h_per_symbol=len(bars3h[SYMBOLS[0]]),
                   duplicate_rows_merged=stats["duplicate_rows"],
                   conflicting_duplicates=stats["conflicts"], files_read=stats["files"],
                   funding_points_in_period={s: sum(1 for t in funding[s][0] if t0 < t <= t1)
                                             for s in SYMBOLS})
    return dict(symbols=list(SYMBOLS), bars1h=bars1h, bars3h=bars3h, funding=funding,
                start=t0, end=t1, data_quality=quality, cache_dir=str(cache))


def scan_excluded_stocks(cache_dir=None):
    """Read-only quality snapshot of the 10 excluded stock symbols."""
    cache = Path(cache_dir or DEFAULT_CACHE_DIR).expanduser()
    out = {"symbols": [], "zero_volume_5m": {}, "zero_volume_streaks": {},
           "split_like": [], "jump_scan": {}}
    if not cache.is_dir():
        return out
    raw, _ = _read_cache(cache, set(STOCK_SYMBOLS), strict=False)
    for sym in STOCK_SYMBOLS:
        if sym not in raw or not raw[sym]:
            continue
        ts = sorted(raw[sym])
        rows = [raw[sym][t] for t in ts]
        out["symbols"].append(sym)
        zeros = [i for i, r in enumerate(rows) if r[5] == 0]
        if zeros:
            out["zero_volume_5m"][sym] = len(zeros)
            run = best = 1
            best_end = zeros[0]
            for a, b in zip(zeros, zeros[1:]):
                run = run + 1 if b == a + 1 else 1
                if run > best:
                    best, best_end = run, b
            out["zero_volume_streaks"][sym] = dict(
                length=best, start=ts[best_end - best + 1], end=ts[best_end])
        jump = max(((rows[i][1] / rows[i - 1][4] if rows[i - 1][4] > 0 else 1.0, i)
                    for i in range(1, len(rows))), key=lambda x: abs(x[0] - 1.0), default=(1.0, 0))
        out["jump_scan"][sym] = round(jump[0], 5)
        if abs(jump[0] - 1.0) > 0.5:
            i = jump[1]
            inv = 1.0 / jump[0] if jump[0] > 0 else 0.0
            out["split_like"].append(dict(
                symbol=sym, at=ts[i], from_close=rows[i - 1][4], to_open=rows[i][1],
                ratio=jump[0], ratio_label=f"{inv:.0f}:1" if inv >= 1 else f"{1 / inv:.0f}:1"))
    return out


# ---------------------------------------------------------------------------
# Causal indicators and fixed candidate signals
# ---------------------------------------------------------------------------
def _true_ranges(highs, lows, closes):
    n = len(closes)
    tr = [0.0] * n
    if n:
        tr[0] = highs[0] - lows[0]
        for i in range(1, n):
            tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                        abs(lows[i] - closes[i - 1]))
    return tr


def wilder_atr(highs, lows, closes, period=14):
    """Wilder ATR; TR[0]=high-low, first value at index period-1 = mean(TR[:period])."""
    n = len(closes)
    out = [None] * n
    if n < period:
        return out
    tr = _true_ranges(highs, lows, closes)
    s = math.fsum(tr[:period])
    out[period - 1] = s / period
    for i in range(period, n):
        s = s - s / period + tr[i]
        out[i] = s / period
    return out


def adx_wilder(highs, lows, closes, period=14):
    """Wilder ADX; first value at index 2*period-1 = mean(DX[period:2*period])."""
    n = len(closes)
    out = [None] * n
    if n < 2 * period:
        return out
    tr = _true_ranges(highs, lows, closes)
    pdm, mdm = [0.0] * n, [0.0] * n
    for i in range(1, n):
        up, down = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        pdm[i] = up if (up > down and up > 0) else 0.0
        mdm[i] = down if (down > up and down > 0) else 0.0
    s_tr, s_p, s_m = math.fsum(tr[1:period + 1]), math.fsum(pdm[1:period + 1]), math.fsum(mdm[1:period + 1])
    dx = [None] * n

    def _dx():
        if s_tr <= 0:
            return 0.0
        pdi, mdi = 100.0 * s_p / s_tr, 100.0 * s_m / s_tr
        return 100.0 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi > 0 else 0.0

    for i in range(period, n):
        if i > period:
            s_tr, s_p, s_m = s_tr - s_tr / period + tr[i], s_p - s_p / period + pdm[i], s_m - s_m / period + mdm[i]
        dx[i] = _dx()
    out[2 * period - 1] = math.fsum(dx[period:2 * period]) / period
    for i in range(2 * period, n):
        out[i] = (out[i - 1] * (period - 1) + dx[i]) / period
    return out


def supertrend_direction(highs, lows, closes, period=10, multiplier=3.0):
    """Standard Supertrend direction (+1 up / -1 down); first ATR bar uses close vs hl2."""
    n = len(closes)
    atr = wilder_atr(highs, lows, closes, period)
    upper, lower, direction = [None] * n, [None] * n, [None] * n
    first = None
    for i in range(n):
        if atr[i] is None:
            continue
        hl2 = (highs[i] + lows[i]) / 2.0
        bu, bl = hl2 + multiplier * atr[i], hl2 - multiplier * atr[i]
        if first is None:
            upper[i], lower[i], direction[i], first = bu, bl, (1 if closes[i] > hl2 else -1), i
            continue
        pu, pl = upper[i - 1], lower[i - 1]
        upper[i] = bu if (bu < pu or closes[i - 1] > pu) else pu
        lower[i] = bl if (bl > pl or closes[i - 1] < pl) else pl
        if direction[i - 1] == 1:
            direction[i] = -1 if closes[i] < lower[i] else 1
        else:
            direction[i] = 1 if closes[i] > upper[i] else -1
    return direction


def precompute_signals(market, candidate):
    """Causal per-symbol signal arrays: entry side, exit/flip reasons, 1h ATR14."""
    if candidate not in CANDIDATES:
        raise ValueError(f"unknown candidate: {candidate}")
    bars, syms = market["bars1h"], market["symbols"]
    n = len(bars[syms[0]])
    out = dict(candidate=candidate, symbols=list(syms), entry={}, strength={}, atr={},
               exit_long_reason={}, exit_short_reason={}, reverse_long={}, reverse_short={})
    for sym in syms:
        h, l, c = ([b[k] for b in bars[sym]] for k in (2, 3, 4))
        atr = wilder_atr(h, l, c, ATR_PERIOD)
        entry, strength = [0] * n, [0.0] * n
        xl, xs, rl, rs = [""] * n, [""] * n, [False] * n, [False] * n
        if candidate == TURTLE:
            for i in range(TURTLE_ENTRY, n):
                hi, lo = max(h[i - TURTLE_ENTRY:i]), min(l[i - TURTLE_ENTRY:i])
                if atr[i] and atr[i] > 0:
                    if c[i] > hi:
                        entry[i], strength[i] = 1, (c[i] - hi) / atr[i]
                    elif c[i] < lo:
                        entry[i], strength[i] = -1, (lo - c[i]) / atr[i]
            for i in range(TURTLE_EXIT, n):
                if c[i] < min(l[i - TURTLE_EXIT:i]):
                    xl[i] = "通道离场"
                if c[i] > max(h[i - TURTLE_EXIT:i]):
                    xs[i] = "通道离场"
        elif candidate == SUPERTREND:
            dirs = supertrend_direction(h, l, c, ST_PERIOD, ST_MULT)
            adx = adx_wilder(h, l, c, ADX_PERIOD)
            for i in range(n):
                d, a = dirs[i], adx[i]
                if d is None or a is None:
                    continue
                strength[i] = a
                if a > ADX_THRESHOLD:
                    entry[i] = d
                if d != 1:
                    xl[i] = "趋势翻转"
                elif a < ADX_THRESHOLD:
                    xl[i] = "ADX离场"
                if d != -1:
                    xs[i] = "趋势翻转"
                elif a < ADX_THRESHOLD:
                    xs[i] = "ADX离场"
        else:  # VOL: 3h resampled ATR14*2 vs 3h close-to-close change
            b3 = market["bars3h"][sym]
            h3, l3, c3 = ([b[k] for b in b3] for k in (2, 3, 4))
            atr3 = wilder_atr(h3, l3, c3, ATR_PERIOD)
            for k in range(15, len(b3)):  # threshold uses prior 3h ATR: atr3[k-1] (shift(1))
                thr = VOL_ATR_MULT * atr3[k - 1]
                chg = c3[k] - c3[k - 1]
                i = 3 * k + 2            # the 1h close that completes 3h bar k
                if i >= n:
                    break
                if thr <= 0:
                    continue
                sig = 1 if chg > thr else (-1 if -chg > thr else 0)
                if sig:
                    entry[i], strength[i] = sig, abs(chg) / thr
                    if sig == -1:
                        rl[i], xl[i] = True, "反向信号"
                    else:
                        rs[i], xs[i] = True, "反向信号"
        out["entry"][sym], out["strength"][sym], out["atr"][sym] = entry, strength, atr
        out["exit_long_reason"][sym], out["exit_short_reason"][sym] = xl, xs
        out["reverse_long"][sym], out["reverse_short"][sym] = rl, rs
    return out


# ---------------------------------------------------------------------------
# Portfolio replay: 1x gross, <=6 positions, equity/6, stops, funding, costs
# ---------------------------------------------------------------------------
def _funding_cost(times, rates, opened, closed, notional, side):
    """Funding cost: positive rate => longs pay shorts (cost = +side*rate*notional)."""
    i = next((j for j, t in enumerate(times) if t > opened), len(times))
    j = i
    while j < len(times) and times[j] <= closed:
        j += 1
    return side * (math.fsum(rates[i:j]) if j > i else 0.0) * notional


def _update_trailing(p, high, low):
    """Update running extreme / activation at a 1h close; effective from next bar."""
    atr = p["atr"]
    if p["side"] == 1:
        p["run_high"] = max(p["run_high"], high)
        if not p["trail_active"] and p["run_high"] >= p["entry"] + TRAIL_ACTIVATE_ATR * atr:
            p["trail_active"] = True
        if p["trail_active"]:
            trail = p["run_high"] - TRAIL_ATR * atr
            if trail > p["hard_stop"]:
                p["stop"], p["stop_kind"] = trail, "移动止损"
    else:
        p["run_low"] = min(p["run_low"], low)
        if not p["trail_active"] and p["run_low"] <= p["entry"] - TRAIL_ACTIVATE_ATR * atr:
            p["trail_active"] = True
        if p["trail_active"]:
            trail = p["run_low"] + TRAIL_ATR * atr
            if trail < p["hard_stop"]:
                p["stop"], p["stop_kind"] = trail, "移动止损"


def run_backtest(market, start, end, candidate, signals, cost_mult=1.0, principal=PRINCIPAL):
    """Event-driven 1h portfolio replay for one candidate / period / cost level.

    Signal at 1h close i -> action at open i+1.  Stops are checked against bar
    i's low/high using the stop known at its open and execute at the next open
    (no intrabar fill-price or ordering assumption).  Trailing stops are updated
    at the close from that bar's high/low and apply from the next bar.  The last
    bar force-closes remaining positions at its close ("区间结束").
    """
    if candidate not in CANDIDATES:
        raise ValueError(f"unknown candidate: {candidate}")
    syms, bars, funding, t0 = market["symbols"], market["bars1h"], market["funding"], market["start"]
    if (start - t0) % HOUR or (end - t0) % HOUR:
        raise ValueError("period must align to 1h UTC grid")
    si, ei = int(round((start - t0) / HOUR)), int(round((end - t0) / HOUR))
    if not (0 <= si < ei <= len(bars[syms[0]])) or end > market["end"]:
        raise ValueError("invalid period for cached 1h bars")
    fee, slip = FEE_BASE * cost_mult, SLIP_BASE * cost_mult
    sym_idx = {s: i for i, s in enumerate(syms)}
    cash, positions, trades = float(principal), {}, []
    curve = [(float(start), float(principal))]
    pending_closes, pending_flips, pending_entries = {}, {}, []
    max_concurrent = 0

    def mark_equity(i, at_time, price_idx):
        eq = cash
        for s, p in positions.items():
            times, rates = funding[s]
            eq += p["side"] * (bars[s][i][price_idx] - p["entry"]) * p["qty"]
            eq -= _funding_cost(times, rates, p["opened"], at_time, p["notional"], p["side"])
        return eq

    def close_pos(p, raw_exit, exit_time, reason, bar_index):
        nonlocal cash
        s = p["sym"]
        exit_fee, exit_slip = fee * p["qty"] * raw_exit, slip * p["qty"] * raw_exit
        total_fee, total_slip = p["entry_fee"] + exit_fee, p["entry_slip"] + exit_slip
        gross = p["side"] * (raw_exit - p["entry"]) * p["qty"]
        times, rates = funding[s]
        fund = _funding_cost(times, rates, p["opened"], exit_time, p["notional"], p["side"])
        cash += gross - exit_fee - exit_slip - fund
        trades.append(dict(
            symbol=s, side=p["side"], strength=p["strength"], entry=p["entry"], exit=raw_exit,
            entry_fill=p["entry"] * (1 + p["side"] * slip), exit_fill=raw_exit * (1 - p["side"] * slip),
            qty=p["qty"], notional=p["notional"], opened=p["opened"], closed=exit_time,
            entry_bar=p["entry_bar"], exit_bar=bar_index, holding_hours=(exit_time - p["opened"]) / HOUR,
            reason=reason, atr=p["atr"], stop_initial=p["hard_stop"], stop_final=p["stop"],
            trail_active=p["trail_active"], gross=gross, fees=total_fee, slippage=total_slip,
            funding=fund, net=gross - total_fee - total_slip - fund))

    def open_position(sym, side, atr, strength, i, t):
        nonlocal cash, max_concurrent
        if sym in positions or len(positions) >= MAX_POSITIONS:
            return False
        raw = bars[sym][i][1]
        if raw <= 0 or atr is None or atr <= 0:
            return False
        eq = mark_equity(i, t, 1)
        gross_now = sum(p["qty"] * bars[s][i][1] for s, p in positions.items())
        target = min(eq / MAX_POSITIONS, max(0.0, eq - gross_now))
        if eq <= 0 or target <= 1e-9:
            return False
        cash -= (fee + slip) * target
        hard_stop = raw - side * STOP_ATR * atr
        positions[sym] = dict(
            sym=sym, side=side, entry=raw, qty=target / raw, notional=target, opened=t,
            entry_bar=i, atr=atr, strength=strength, hard_stop=hard_stop, stop=hard_stop,
            stop_kind="止损", trail_active=False, run_high=raw, run_low=raw,
            entry_fee=fee * target, entry_slip=slip * target, stop_hit=False)
        max_concurrent = max(max_concurrent, len(positions))
        return True

    for i in range(si, ei):
        t, T = t0 + i * HOUR, t0 + (i + 1) * HOUR
        # 1. pending exits / flips / entries execute at this bar's open
        for sym in list(pending_closes):
            p = positions.pop(sym, None)
            if p is not None:
                close_pos(p, bars[sym][i][1], t, pending_closes[sym], i)
        for sym, (new_side, atr, strength) in list(pending_flips.items()):
            p = positions.pop(sym, None)
            if p is not None:
                close_pos(p, bars[sym][i][1], t, "反向信号", i)
                open_position(sym, new_side, atr, strength, i, t)
        for sym, side, atr, strength in pending_entries:
            if len(positions) >= MAX_POSITIONS:
                break
            open_position(sym, side, atr, strength, i, t)
        pending_closes, pending_flips, pending_entries = {}, {}, []

        # 2. stops: level known at the open; exit at next open if the bar range hits it
        for sym, p in positions.items():
            b = bars[sym][i]
            p["stop_hit"] = False
            if p["side"] == 1 and b[3] <= p["stop"]:
                p["stop_hit"], p["stop_reason"] = True, p["stop_kind"]
            elif p["side"] == -1 and b[2] >= p["stop"]:
                p["stop_hit"], p["stop_reason"] = True, p["stop_kind"]

        # 3. mark-to-market equity at this close
        curve.append((T, mark_equity(i, T, 4)))
        if i == ei - 1:
            for sym in list(positions):
                close_pos(positions.pop(sym), bars[sym][i][4], T, "区间结束", i)
            curve[-1] = (T, cash)
            break

        # 4. close-based exits, Vol flips, trailing update, next-open entries
        new_closes, new_flips = {}, {}
        for sym, p in positions.items():
            if p["stop_hit"]:
                new_closes[sym] = p["stop_reason"]
                continue
            s = p["side"]
            if (signals["reverse_long"] if s == 1 else signals["reverse_short"])[sym][i]:
                atr = signals["atr"][sym][i]
                if atr is not None and atr > 0:
                    new_flips[sym] = (-s, atr, signals["strength"][sym][i])
                    continue
            reason = (signals["exit_long_reason"] if s == 1 else signals["exit_short_reason"])[sym][i]
            if reason:
                new_closes[sym] = reason
                continue
            _update_trailing(p, bars[sym][i][2], bars[sym][i][3])
        entries = []
        for sym in syms:
            if sym in positions:
                continue
            side, atr = signals["entry"][sym][i], signals["atr"][sym][i]
            if side and atr is not None and atr > 0:
                st = signals["strength"][sym][i]
                entries.append((-st, sym_idx[sym], sym, side, atr, st))
        entries.sort()
        pending_closes, pending_flips = new_closes, new_flips
        pending_entries = [(e[2], e[3], e[4], e[5]) for e in entries]
    return dict(trades=trades, curve=curve, max_concurrent=max_concurrent, ending_equity=cash)


# ---------------------------------------------------------------------------
# Metrics, robustness and pre-registered gates
# ---------------------------------------------------------------------------
def max_drawdown(curve, principal=PRINCIPAL):
    peak, worst = float(principal), 0.0
    for _, eq in curve:
        peak = max(peak, eq)
        worst = max(worst, 1.0 - eq / peak if peak > 0 else 1.0)
    return worst


def daily_pnl(trades, start, end):
    """UTC-day realized net; a trade closing at the period end belongs to the last day."""
    out = [0.0] * int(round((end - start) / DAY))
    for t in trades:
        idx = max(0, min(len(out) - 1, int((float(t["closed"]) - start) // DAY)))
        out[idx] += float(t["net"])
    return out


def time_block_nets(trades, start, end, n_blocks=TIME_BLOCKS):
    span, out = (end - start) / n_blocks, [0.0] * n_blocks
    for t in trades:
        idx = max(0, min(n_blocks - 1, int((float(t["closed"]) - start) // span)))
        out[idx] += float(t["net"])
    return out


def block_bootstrap(daily, block=BOOTSTRAP_BLOCK, reps=BOOTSTRAP_REPS, seed=BOOTSTRAP_SEED):
    """Moving-block bootstrap of summed daily net; descriptive uncertainty only."""
    n = len(daily)
    if n == 0 or reps <= 0:
        return None
    block = max(1, min(block, n))
    rng = random.Random(seed)
    totals = []
    for _ in range(reps):
        total, take = 0.0, 0
        while take < n:
            s = rng.randrange(0, n - block + 1)
            use = min(block, n - take)
            total += math.fsum(daily[s:s + block][:use])
            take += use
        totals.append(total)
    totals.sort()
    q = lambda p: totals[int(p * (len(totals) - 1))]
    return dict(block=block, reps=reps, seed=seed, p05=q(0.05), p50=q(0.50), p95=q(0.95),
                p_le_zero=sum(1 for x in totals if x <= 0) / len(totals))


def deflated_sharpe(daily, n_trials=DSR_TRIALS):
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio of daily net series."""
    vals = [float(x) for x in daily]
    t = len(vals)
    if t < 3:
        return None
    mean = math.fsum(vals) / t
    var = math.fsum((x - mean) ** 2 for x in vals) / (t - 1)
    if var <= 0:
        return None
    sr = mean / math.sqrt(var)
    m2 = math.fsum((x - mean) ** 2 for x in vals) / t
    if m2 <= 0:
        return None
    m3 = math.fsum((x - mean) ** 3 for x in vals) / t
    m4 = math.fsum((x - mean) ** 4 for x in vals) / t
    skew, kurt = m3 / m2 ** 1.5, m4 / m2 ** 2
    gamma = 0.5772156649015329
    nd = statistics.NormalDist()
    exp_max = math.sqrt(1.0 / (t - 1)) * (
        (1 - gamma) * nd.inv_cdf(1 - 1 / n_trials) + gamma * nd.inv_cdf(1 - 1 / (n_trials * math.e)))
    denom = 1 - skew * sr + (kurt - 1) / 4.0 * sr * sr
    if denom <= 0:
        return None
    z = (sr - exp_max) * math.sqrt(t - 1) / math.sqrt(denom)
    return dict(dsr=nd.cdf(z), sr_daily=sr, sr_annual=sr * math.sqrt(365.0),
                expected_max_sr=exp_max, skew=skew, kurtosis=kurt, n_days=t, n_trials=n_trials)


def summarize_run(result, start, end, candidate, cost_mult, principal=PRINCIPAL):
    """Metrics + robustness fields for one period / candidate / cost run."""
    trades, curve = result["trades"], result["curve"]
    nets = [float(t["net"]) for t in trades]
    wins, losses = [x for x in nets if x > 0], [x for x in nets if x < 0]
    total = math.fsum(nets)
    gross = math.fsum(float(t["gross"]) for t in trades)
    fees = math.fsum(float(t["fees"]) for t in trades)
    slip = math.fsum(float(t["slippage"]) for t in trades)
    fund = math.fsum(float(t["funding"]) for t in trades)
    days, daily = (end - start) / DAY, daily_pnl(trades, start, end)
    best_i = max(range(len(daily)), key=daily.__getitem__) if daily else None
    worst_i = min(range(len(daily)), key=daily.__getitem__) if daily else None
    sym_net, sym_trades = defaultdict(float), defaultdict(int)
    for t in trades:
        sym_net[t["symbol"]] += float(t["net"])
        sym_trades[t["symbol"]] += 1
    best_sym = max(sym_net, key=sym_net.get) if sym_net else None
    joint = (math.fsum(float(t["net"]) for t in trades
                       if t["symbol"] != best_sym
                       and max(0, min(len(daily) - 1, int((float(t["closed"]) - start) // DAY))) != best_i)
             if best_i is not None and best_sym is not None else None)
    by_dir = {}
    for side, label in ((1, "long"), (-1, "short")):
        ts = [t for t in trades if t["side"] == side]
        ns = [float(t["net"]) for t in ts]
        by_dir[label] = dict(
            trades=len(ts), entry_batches=len({round(float(t["opened"])) for t in ts}),
            net=math.fsum(ns), win_rate=(sum(1 for x in ns if x > 0) / len(ns) if ns else None),
            avg_trade=(math.fsum(ns) / len(ns) if ns else None),
            gross=math.fsum(float(t["gross"]) for t in ts),
            fees=math.fsum(float(t["fees"]) for t in ts),
            funding=math.fsum(float(t["funding"]) for t in ts))
    blocks = time_block_nets(trades, start, end)
    reasons, reason_net = defaultdict(int), defaultdict(float)
    for t in trades:
        reasons[t["reason"]] += 1
        reason_net[t["reason"]] += float(t["net"])
    holds = sorted((float(t["closed"]) - float(t["opened"])) / HOUR for t in trades)
    gw, gl = math.fsum(wins), math.fsum(losses)
    avg_win, avg_loss = (gw / len(wins) if wins else None), (gl / len(losses) if losses else None)
    dd = max_drawdown(curve, principal)
    return dict(
        period=None, candidate=candidate, cost_mult=cost_mult, principal=principal, days=days,
        trades=len(trades), fills=2 * len(trades), wins=len(wins), losses=len(losses),
        flats=len(trades) - len(wins) - len(losses),
        win_rate=(len(wins) / len(trades) if trades else None),
        net=total, gross=gross, fees=fees, slippage=slip, funding=fund,
        return_pct=(total / principal * 100.0 if principal else None),
        avg_trade=(total / len(trades) if trades else None), avg_win=avg_win, avg_loss=avg_loss,
        payoff=(avg_win / abs(avg_loss) if avg_win and avg_loss else None),
        profit_factor=(gw / abs(gl) if gl < 0 else None), gross_profit=gw, gross_loss=gl,
        max_dd=dd, max_dd_le_8pct=dd <= 0.08, max_dd_le_15pct=dd <= 0.15,
        ending_equity=result["ending_equity"], max_concurrent=result["max_concurrent"],
        daily_net=daily, daily_mean=(math.fsum(daily) / len(daily) if daily else None),
        positive_days=sum(1 for x in daily if x > 0),
        best_day=dict(date=utc_text(start + best_i * DAY, "%Y-%m-%d"), net=daily[best_i]) if best_i is not None else None,
        worst_day=dict(date=utc_text(start + worst_i * DAY, "%Y-%m-%d"), net=daily[worst_i]) if worst_i is not None else None,
        net_ex_best_day=(total - daily[best_i] if best_i is not None else None),
        net_ex_best_symbol=(total - sym_net[best_sym] if best_sym is not None else None),
        net_ex_best_day_and_symbol=joint,
        best_symbol=(dict(symbol=best_sym, net=sym_net[best_sym],
                          share=(sym_net[best_sym] / total if total > 0 else None)) if best_sym is not None else None),
        by_symbol={s: dict(trades=sym_trades[s], net=sym_net[s]) for s in sym_net},
        by_direction=by_dir,
        independent_batches=dict(long=by_dir["long"]["entry_batches"], short=by_dir["short"]["entry_batches"],
                                 total=len({round(float(t["opened"])) for t in trades})),
        time_blocks=[dict(index=j, start=start + (end - start) * j / TIME_BLOCKS,
                          end=start + (end - start) * (j + 1) / TIME_BLOCKS, net=x) for j, x in enumerate(blocks)],
        positive_blocks=sum(1 for x in blocks if x > 0),
        exit_reasons=dict(reasons), exit_reason_net={k: reason_net[k] for k in reasons},
        avg_holding_hours=(math.fsum(holds) / len(holds) if holds else None),
        median_holding_hours=(statistics.median(holds) if holds else None),
        bootstrap=block_bootstrap(daily, reps=BOOTSTRAP_REPS), dsr=deflated_sharpe(daily))


def evaluate_gates(dev_2x, val_2x, dev_base, val_base):
    """Pre-registered acceptance gates (OKX_V18_PLAN.md, frozen before first run)."""
    bs = val_2x["best_symbol"]
    items = [
        ("G1 dev 2× net > 0", dev_2x["net"] > 0),
        ("G1 val 2× net > 0", val_2x["net"] > 0),
        ("G1 dev base net > 0", dev_base["net"] > 0),
        ("G1 val base net > 0", val_base["net"] > 0),
        ("G2 val fills ≥ 300 (entry fills, conservative)", val_2x["trades"] >= 300),
        ("G2 val long entry batches ≥ 40", val_2x["independent_batches"]["long"] >= 40),
        ("G2 val short entry batches ≥ 40", val_2x["independent_batches"]["short"] >= 40),
        ("G2 no symbol > 40% of val net", bs is not None and bs["share"] is not None and bs["share"] <= 0.40),
        ("G3 val net ex best day > 0", val_2x["net_ex_best_day"] is not None and val_2x["net_ex_best_day"] > 0),
        ("G3 val net ex best symbol > 0", val_2x["net_ex_best_symbol"] is not None and val_2x["net_ex_best_symbol"] > 0),
        ("G3 ≥ 2/5 val time blocks positive", val_2x["positive_blocks"] >= 2),
        ("G4 val max drawdown ≤ 15%", val_2x["max_dd"] is not None and val_2x["max_dd"] <= 0.15),
        ("G4 val bootstrap p05 > 0", val_2x["bootstrap"] is not None and val_2x["bootstrap"]["p05"] > 0),
        ("G5 val DSR (N=3) > 0.95", val_2x["dsr"] is not None and val_2x["dsr"]["dsr"] > 0.95),
        ("G5 val 2× cost-stress net > 0", val_2x["net"] > 0),
    ]
    failed = [name for name, ok in items if not ok]
    return dict(passed=not failed, failed=failed,
                items=[dict(gate=name, passed=bool(ok)) for name, ok in items])


def run_research(market=None, cache_dir=None, *, splits=None, candidates=CANDIDATES,
                 principal=PRINCIPAL, bootstrap_reps=BOOTSTRAP_REPS, include_stock_scan=True):
    """Run every pre-registered candidate on dev and val at both cost levels."""
    if market is None:
        market = load_market(cache_dir or DEFAULT_CACHE_DIR)
    use_splits = dict(SPLITS if splits is None else splits)
    for name, (a, b) in use_splits.items():
        if not (market["start"] <= a < b <= market["end"]):
            raise ValueError(f"split {name} outside market range")
    global BOOTSTRAP_REPS
    old_reps, BOOTSTRAP_REPS = BOOTSTRAP_REPS, int(bootstrap_reps)
    try:
        runs = {p: {} for p in use_splits}
        for cand in candidates:
            sig = precompute_signals(market, cand)
            for period, (a, b) in use_splits.items():
                runs[period][cand] = {}
                for mult, tag in ((1.0, "1.0"), (STRESS_MULT, "2.0")):
                    m = summarize_run(run_backtest(market, a, b, cand, sig, cost_mult=mult, principal=principal),
                                      a, b, cand, mult, principal)
                    m["period"] = period
                    runs[period][cand][tag] = m
    finally:
        BOOTSTRAP_REPS = old_reps
    gates = {c: evaluate_gates(runs["dev"][c]["2.0"], runs["val"][c]["2.0"],
                               runs["dev"][c]["1.0"], runs["val"][c]["1.0"]) for c in candidates}
    any_pass = any(g["passed"] for g in gates.values())
    src_cache = str(cache_dir or market.get("cache_dir") or DEFAULT_CACHE_DIR)
    meta = dict(
        plan="btc_event_bot/OKX_V18_PLAN.md", preregistered=True, live_trading=False,
        network_used=False, data_start=market["start"], data_end=market["end"],
        splits={k: list(v) for k, v in use_splits.items()}, symbols=list(market["symbols"]),
        n_symbols=len(market["symbols"]), candidate_labels={c: CANDIDATE_LABELS[c] for c in candidates},
        principal=principal, fee_bps=FEE_BASE * 10000, slip_bps=SLIP_BASE * 10000,
        stress_mult=STRESS_MULT, max_positions=MAX_POSITIONS, stop_atr=STOP_ATR,
        trail_atr=TRAIL_ATR, trail_activate_atr=TRAIL_ACTIVATE_ATR,
        bootstrap=dict(reps=int(bootstrap_reps), block=BOOTSTRAP_BLOCK, seed=BOOTSTRAP_SEED),
        dsr_trials=DSR_TRIALS, time_blocks=TIME_BLOCKS, cache_dir=src_cache,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    return dict(meta=meta, data_quality=market.get("data_quality", {}),
                excluded_stocks=scan_excluded_stocks(src_cache) if include_stock_scan else {},
                runs=runs, gates=gates,
                verdict=dict(any_pass=any_pass, text=(
                    "至少一个候选通过全部预注册门槛；按计划仅可进入 6–8 周影子前瞻，不能直接实盘。"
                    if any_pass else
                    "无候选通过预注册门槛；按计划停止，不新增参数网格，不改预注册/止损。")))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _f(x, nd=2):
    return "—" if x is None else f"{x:,.{nd}f}"


def _p(x, nd=1):
    return "—" if x is None else f"{x * 100:.{nd}f}%"


def _signed(x, nd=2):
    return "—" if x is None else f"{x:+,.{nd}f}"


def _pf(m):
    return f"{m['profit_factor']:.2f}" if m["profit_factor"] is not None else ("∞" if m["wins"] > 0 and m["losses"] == 0 else "—")


def format_summary(res):
    m = res["meta"]
    lines = ["V18 low-frequency pre-registered read-only replay",
             f"data {utc_text(m['data_start'])} -> {utc_text(m['data_end'])} UTC | dev {utc_text(m['splits']['dev'][0])} -> {utc_text(m['splits']['dev'][1])} | val {utc_text(m['splits']['val'][0])} -> {utc_text(m['splits']['val'][1])}",
             f"cost {m['fee_bps']:.0f}bp fee + {m['slip_bps']:.0f}bp slip/side; stress x{m['stress_mult']:.0f} (primary). No network, no DB, no live orders."]
    for period in ("dev", "val"):
        lines += ["", f"=== {period.upper()} ===",
                  f"{'candidate':26s} {'cost':>4s} {'trades':>6s} {'net':>9s} {'gross':>9s} {'fees':>7s} {'fund':>7s} {'win%':>6s} {'PF':>5s} {'maxDD':>7s} {'dailyNet':>8s}"]
        for cand in m["candidate_labels"]:
            for tag in ("1.0", "2.0"):
                r = res["runs"][period][cand][tag]
                lines.append(f"{cand:26s} {tag:>4s} {r['trades']:>6d} {r['net']:>9.2f} {r['gross']:>9.2f} {r['fees']:>7.2f} {r['funding']:>7.2f} {_p(r['win_rate']):>6s} {_pf(r):>5s} {_p(r['max_dd']):>7s} {_f(r['daily_mean']):>8s}")
    lines += ["", "=== GATES (2x primary; base net also checked) ==="]
    for cand, g in res["gates"].items():
        lines.append(f"{cand:26s} {'PASS' if g['passed'] else 'FAIL'}  failed={len(g['failed'])}")
        lines += [f"    - {name}" for name in g["failed"]]
    lines += ["", res["verdict"]["text"]]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="V18 pre-registered low-frequency read-only bar replay (research only)")
    parser.add_argument("--cache-dir", default=None, help="okx-v3 cache directory (default: BTC_OKX_V3_CACHE or Application Support)")
    parser.add_argument("--json", action="store_true", help="print full JSON result")
    args = parser.parse_args(argv)
    res = run_research(load_market(args.cache_dir or DEFAULT_CACHE_DIR))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(format_summary(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
