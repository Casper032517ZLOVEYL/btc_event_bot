"""Causal V7 price patterns, pressure confirmation and a portable paper-only predictor."""

from dataclasses import replace
from math import isfinite, log1p
from struct import pack, unpack

from .v3_policy import raw_value
from .v4_policy import FEATURES, confirmed as check_flow, posterior, permitted
from .v5_policy import context as validated, accepted, passed, ASSETS
from .v6_policy import TIER_ID, TIERS, risk_terms, sizing, ProtectedRunner, open_position
from .v4_frozen import sigmoid
from .v33_policy import enrich
from .okx_swaps import COINS

PLAN = "8dfcee649c9d9bf9f4a7629fc35409deb27ca51c0f103c029340bb3398a56903"
STYLES = ("假突破收回", "扫过区间后收回", "资金费异常", "趋势回踩或突破", "区间反转")
MODES = ("hold30", "hold120")
FAMILIES = ("linear", "lightgbm", "catboost")
STATES = ("rule", "markov")
EXECUTIONS = ("market", "limit")


def quote_horizon(s):
    return 7200


def published(at, rates):
    # Do not use the current interval's eventual fee, or a just-ended interval
    # until one full five-minute candle has elapsed since publication.
    stamp = ((at - 300) // 28800) * 28800
    rate = rates.get(stamp)
    return rate if rate is not None and isfinite(rate) else None


def pattern(b, atr, rate):
    """Same OHLCV rule before book confirmation, for all time segments."""
    _, o, h, l, c, vol = b[-1]
    if vol <= 0 or h <= l or atr <= 0:
        return None
    prior = b[-14:-2]
    hi = max(x[2] for x in prior)
    lo = min(x[3] for x in prior)
    prev = b[-2][4]
    d = 1 if c > o else -1 if c < o else 0
    if not d or hi <= lo:
        return None
    edge = lo if d > 0 else hi
    if d * (prev - edge) < 0 and lo < c < hi and d * (c - edge) >= 0.05 * atr:
        return 0, d, edge
    ref = b[-13:-1]
    low = min(r[3] for r in ref)
    high = max(r[2] for r in ref)
    wick = o - l if d > 0 else h - o
    edge = low if d > 0 else high
    if (
        low < c < high
        and (l < low) != (h > high)
        and (l < low if d > 0 else h > high)
        and wick >= 0.25 * atr
        and vol * 12 >= sum(r[5] for r in ref)
    ):
        return 1, d, edge
    # Previous settled funding >= 2 bp against a crowded direction.
    if rate is not None and d * rate <= -0.0002 and d * (c - prev) > 0 and d * (c - b[-4][4]) > 0:
        return 2, d, prev
    move = prev - b[-13][4]
    path = sum(abs(y[4] - x[4]) for x, y in zip(ref, ref[1:]))
    ema_proxy = sum(x[4] for x in ref[-6:]) / 6
    if path > 0 and d * move >= 0.32 * path and d * (c - b[-4][4]) > 0:
        if l <= ema_proxy <= h and d * (c - ema_proxy) > 0:
            return 3, d, ema_proxy
        boundary = high if d > 0 else low
        if d * (c - boundary) > 0 and vol * 12 >= sum(x[5] for x in ref):
            return 3, d, boundary
    if (
        abs(move) < 0.3 * path
        and high - low >= 2.8 * atr
        and 0 <= d * (c - edge) <= 0.3 * (high - low)
        and d * (c - prev) > 0
    ):
        return 4, d, edge
    return None


def context(sym, history, tick, histories, btc, *, settled=None):
    ctx = validated(sym, history, tick, histories, btc)
    if not ctx:
        return None
    seed, b, peers, atr, state, persist, eff, avg, cap, market = ctx
    rate = published(seed.at, settled or {})
    candidate = pattern(b, atr, rate)
    if candidate is None:
        return None
    style, d, edge = candidate
    _, o, h, l, c, v = b[-1]
    base = (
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
        d * (2 * c - l - h) / max(h - l, tick),
        cap,
    )
    s = enrich(replace(seed, side=d, features=base), peers)
    if not s:
        return None
    confidence = posterior(b)[int(d < 0) if style == 3 else 2]
    return s, confidence, d * market


def confirmed(ctx, snapshots, buy, sell, previous, tick):
    if ctx is None:
        return None
    s = check_flow(ctx, snapshots, buy, sell, previous, tick)
    if s is None:
        return None
    # V4 treats style 2 as range reversion. Here only the reversal group is exempt.
    weak = float(s.features[0] != 4 and s.features[FEATURES.index("efficiency_15m")] < 0.1)
    return replace(s, features=s.features[:-2] + (weak, s.features[-1]))


def head(model, x):
    if "oblivious" not in model:
        return raw_value(model, x)
    if model["width"] != len(x):
        raise ValueError("CatBoost width mismatch")
    values = [unpack("f", pack("f", v))[0] for v in x]
    result = 0.0
    for splits, leaves in model["oblivious"]:
        index = sum((values[i] > border) << k for k, (i, border) in enumerate(splits))
        result += leaves[index]
    return model["bias"] + model["scale"] * result


def forecast(bundle, s):
    if not accepted(s, bundle["pools"]) or not permitted(s, bundle["state"]):
        return None
    if not all(map(isfinite, s.features)):
        raise ValueError("Non-finite V7 features")
    m = bundle["models"].get("coin" if s.symbol in COINS else "equity")
    if m is None:
        return None
    x = [min(hi, max(lo, s.features[i])) for i, lo, hi in zip(m["fields"], m["lo"], m["hi"])]
    raw = {k: head(h, x) for k, h in m["heads"].items()}
    if not all(map(isfinite, raw.values())):
        raise ValueError("Non-finite V7 prediction")
    a, b = m["calibration"]
    p = sigmoid(a * sigmoid(raw["win"]) + b)
    ev = m["slope"] * raw["net"] + m["offset"]
    fav = max(0.0, raw["mfe"])
    bad = max(0.0, raw["mae"])
    allowed = ev > 0 and raw["net"] > 0 and fav > bad
    return dict(probability=p, expected=ev, allowed=allowed, mfe=fav, mae=bad)
