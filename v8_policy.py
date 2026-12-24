"""Shared V8 signals and portable prediction. No account or order API."""

from dataclasses import replace
from math import isfinite, log1p

from .v3_policy import raw_value
from .v33_policy import enrich
from .v4_frozen import sigmoid
from .v4_policy import FEATURES, confirmed
from .v5_policy import context as validated
from .v6_policy import sizing, open_position, TIER_ID
from .okx_swaps import COINS, STOCKS

PLAN = "ba61c5fa5d8393a2b052d892b714c7c3cd6df4f1caeee7adc6fdd3859faaa1a5"
STYLES = ("趋势突破", "趋势回踩", "震荡回归")
GROUPS = ("coin-long", "coin-short", "equity-long", "equity-short")
EXECUTIONS = ("market", "limit")
FACTORS = ("efficiency_1h", "excess_15m", "breadth_1h", "pressure", "signed_flow", "cost_r")
FIELDS = tuple(FEATURES.index(k) for k in FACTORS)
MODE = "hold30"


def route(b, state, atr):
    _, o, high, low, c, v = b[-1]
    prior = b[-13:-1]
    top, bottom = max(x[2] for x in prior), min(x[3] for x in prior)
    d = (c > o) - (c < o)
    if not d or min(v, atr) <= 0 or top <= bottom:
        return None
    if state == d:
        edge = top if d > 0 else bottom
        if d * (c - edge) > 0 and 12 * v >= sum(r[5] for r in prior):
            return 0, d, edge
        center = sum(r[4] for r in prior[-6:]) / 6
        if low <= center <= high and d * (c - center) > 0 and d * (c - prior[-1][4]) > 0:
            return 1, d, center
    if state == 0 and top - bottom >= 3 * atr:
        edge = bottom if d > 0 else top
        wick = o - low if d > 0 else high - o
        if 0 < d * (c - edge) < 0.3 * (top - bottom) and wick >= 0.25 * atr:
            return 2, d, edge
    return None


def context(sym, history, tick, histories, btc):
    return from_context(validated(sym, history, tick, histories, btc), tick)


def from_context(ctx, tick, volume_avg=None):
    if not ctx:
        return None
    seed, bars, peers, atr, state, persist, eff, avg, cap, market = ctx
    signal = route(bars, state, atr)
    if not signal:
        return None
    style, d, edge = signal
    _, o, h, l, c, v = bars[-1]
    features = (
        style,
        d,
        d * eff,
        persist,
        atr / c,
        d * (c - bars[-4][1]) / atr,
        d * (c - o) / atr,
        log1p(v / (volume_avg or avg)),
        avg,
        tick / c,
        d * (c - edge) / atr,
        d * (2 * c - l - h) / (h - l),
        cap,
    )
    s = enrich(replace(seed, side=d, features=features), peers)
    if not s:
        return None
    if style != 2 and s.features[FEATURES.index("efficiency_15m")] < -0.35:
        return None
    return s, persist, d * market


def group(s):
    if s.symbol not in COINS + STOCKS or s.side not in (-1, 1):
        raise ValueError("Unknown market or side")
    return ("coin" if s.symbol in COINS else "equity") + ("-long" if s.side == 1 else "-short")


def accepted(s, pools):
    return (
        len(s.features) == len(FEATURES)
        and all(map(isfinite, s.features))
        and s.features[0] in pools.get(group(s), ())
    )


def forecast(bundle, s):
    if not accepted(s, bundle["pools"]):
        return None
    m = bundle["models"].get(group(s))
    if not m:
        return None
    x = [max(lo, min(hi, s.features[i])) for lo, hi, i in zip(m["lo"], m["hi"], FIELDS)]
    logit = raw_value(m["win"], x)
    raw = raw_value(m["net"], x)
    p = sigmoid(m["prob_slope"] * logit + m["prob_bias"])
    ev = m["slope"] * raw + m["offset"]
    if not all(map(isfinite, (logit, raw, p, ev, m["break_even"]))):
        raise ValueError("Invalid prediction")
    return dict(probability=p, expected=ev, allowed=raw > 0 and ev > 0 and p > m["break_even"])
