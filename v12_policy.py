"""Causal V12 entry routes. No access to returns, prospective candles or wallet."""

from dataclasses import replace
from math import ceil, log1p
from statistics import median
from .v5_policy import context as quality
from .v33_policy import enrich
from .v4_policy import FEATURES
from .v9_policy import closed
from .okx_swaps import COINS

LABELS = {"relay": "趋势接力", "sweep": "扫区间收回", "breadth": "强弱扩散"}
NAMES = tuple(name + "-" + side for name in LABELS for side in ("short", "long"))
CONTROL = "v11-short"


def routes(b, state, peers):
    """Return independent proposals on the 15-minute boundary."""
    t, o, _, _, c, _ = b[-1]
    d = (c > o) - (c < o)
    if not d or (t + 300) % 900:
        return {}
    prior = b[-15:-3]
    last = b[-3:]
    extreme = max(r[2] for r in last)
    low = min(r[3] for r in last)
    high0 = max(r[2] for r in prior)
    low0 = min(r[3] for r in prior)
    center = sum(r[4] for r in prior) / 12
    side = "long" if d == 1 else "short"

    def breaks(rows):
        return c > max(r[2] for r in rows) if d == 1 else c < min(r[3] for r in rows)

    result = {}
    if state == d and low <= center <= extreme and d * (c - center) > 0 and breaks(b[-2:-1]):
        result["relay-" + side] = (1, d, center)
    if low0 < c < high0 and d * (c - b[-2][4]) > 0:
        if d == 1 and low < low0 and extreme <= high0:
            result["sweep-long"] = (2, d, low0)
        if d == -1 and extreme > high0 and low >= low0:
            result["sweep-short"] = (2, d, high0)
    if d * (last[1][4] - last[0][1]) < 0 and breaks(last[:2]) and len(peers) == len(COINS) - 1:
        own = d * (c / b[-13][4] - 1)
        signed = [d * r for r in peers]
        if 3 * sum(x > 0 for x in signed) >= 2 * len(signed) and own > max(0, median(signed)):
            result["breadth-" + side] = (
                0,
                d,
                max(r[2] for r in last[:2]) if d == 1 else min(r[3] for r in last[:2]),
            )
    return result


def proposals(sym, history, tick, peers, hours):
    ctx = quality(sym, history, tick, peers, peers["BTC"])
    if not ctx:
        return {}
    seed, b, _, _, state, persist, eff, avg, cap, btc = ctx
    if seed.at % 900 or set(peers) != set(COINS):
        return {}
    if any(
        len(p) < 49 or p[-1][0] != seed.at - 300 or p[-13][0] != seed.at - 3900 for p in peers.values()
    ):
        return {}
    others = [p[-1][4] / p[-13][4] - 1 for k, p in peers.items() if k != sym]
    candidates = routes(b, state, others)
    if not candidates:
        return {}
    hour = closed(hours, seed.at // 3600 * 3600, 3600)
    if not hour or any(abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(hour, hour[1:])):
        return {}
    atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(hour[-15:-1], hour[-14:])) / 14
    _, o, h, l, c, v = b[-1]
    if not max(6 * tick, c * 0.0012) <= atr <= 0.02 * c or min(x[5] for x in hour[-3:]) <= 0:
        return {}
    if hour[-1][2] - hour[-1][3] > 4 * max(tick, sum(x[2] - x[3] for x in hour[-49:-1]) / 48):
        return {}
    result = {}
    for name, (style, d, edge) in candidates.items():
        values = (
            style,
            d,
            d * eff,
            persist,
            atr / c,
            d * (c - b[-4][1]) / atr,
            d * (c - o) / atr,
            log1p(v / avg),
            avg,
            tick / c,
            d * (c - edge) / atr,
            d * (2 * c - l - h) / max(tick, h - l),
            cap,
        )
        s = enrich(replace(seed, side=d, features=values, distance=ceil(1.4 * atr / tick) * tick), peers)
        if s and (style == 2 or s.features[FEATURES.index("efficiency_15m")] >= -0.35):
            result[name] = (s, persist, d * btc)
    return result
