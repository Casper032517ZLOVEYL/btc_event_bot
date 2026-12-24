"""Direction research only. Never turn a 5m bar into a fill or L2 data."""

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from .v7_history import history, rates, FIRST, DAY, START, SYMBOLS
from .v7_policy import pattern, published, STYLES, ASSETS, COINS
from .v32_data import BATCHES, ROOT, read

BLOCK = 38 * DAY


def long_pass(windows):
    active = [w for w in windows if w["n"]]
    return (
        len(active) >= 2
        and sum(w["n"] for w in active) >= 30
        and sum(w["sum_bp"] for w in active) > 0
        and 2 * sum(w["sum_bp"] > 0 for w in active) > len(active)
    )


def measure(bars, settled, tick):
    # One closed confirmation bar is deliberately skipped before the entry reference.
    result = defaultdict(list)
    busy = {}
    for i in range(15, len(bars) - 7):
        t = bars[i][0]
        if not FIRST <= t < START or t + 2100 >= FIRST + ((t - FIRST) // BLOCK + 1) * BLOCK:
            continue
        if t + 2100 >= (t // 28800 + 1) * 28800:
            continue
        b = bars[i - 15 : i]
        atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(b, b[1:])) / 14
        if not max(6 * tick, b[-1][4] * 0.0012) <= atr <= 0.02 * b[-1][4]:
            continue
        candidate = pattern(b, atr, published(t, settled))
        if candidate is None:
            continue
        style, side, _ = candidate
        if t + 300 < busy.get(style, 0) or min(bars[i + 1][5], bars[i + 7][5]) <= 0:
            continue
        busy[style] = t + 2100
        result[style, (t - FIRST) // BLOCK].append(10000 * side * (bars[i + 7][1] / bars[i + 1][1] - 1))
    return result


def run(first=FIRST):
    series = defaultdict(list)
    audit = {}
    left, n = BATCHES[0]
    specs = read(ROOT / f"bars-{left}-{n}", "specs")
    for sym in SYMBOLS.values():
        bars = history(sym, first)
        funding = {t: v for t, v in rates(sym).items() if t < START}
        audit[sym] = dict(
            first=bars[0][0],
            end=bars[-1][0] + 300,
            bars=len(bars),
            rates=len(funding),
            sha256=hashlib.sha256(
                json.dumps([bars, sorted(funding.items())], separators=(",", ":")).encode()
            ).hexdigest(),
        )
        asset = "coin" if sym in COINS else "equity"
        for (style, k), values in measure(bars, funding, specs[sym]["tickSz"]).items():
            series[asset, style, k].extend(values)
        print("history", sym, len(bars), len(funding), flush=True)
    rows = {}
    for asset in ASSETS:
        for style in range(len(STYLES)):
            splits = []
            for k in range(4):
                vals = series[asset, style, k]
                splits.append(
                    dict(
                        start=FIRST + k * BLOCK, end=FIRST + (k + 1) * BLOCK, n=len(vals), sum_bp=sum(vals)
                    )
                )
            n = sum(w["n"] for w in splits)
            rows[f"{asset}-{style}"] = dict(
                windows=splits,
                n=n,
                mean_bp=sum(w["sum_bp"] for w in splits) / n if n else None,
                passed=long_pass(splits),
            )
    return dict(audit=audit, rows=rows, first=first, end=START)
