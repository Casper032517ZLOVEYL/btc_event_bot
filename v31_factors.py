"""Causal V3.1 features and portable inference, without a training runtime dependency."""

from math import ceil, cos, isfinite, log1p, pi, sin, sqrt
from .okx_swaps import COINS
from .v3_policy import Signal, regime, cost_ratio, raw_value

FIELDS = (
    "side",
    "trend",
    "pullback",
    "reversion",
    "crypto",
    "momentum_5",
    "momentum_15",
    "momentum_60",
    "momentum_120",
    "efficiency",
    "persistence",
    "atr_fraction",
    "relative_volume",
    "bar_range",
    "wick_balance",
    "close_location",
    "vwap_deviation",
    "zscore",
    "breakout",
    "range_position",
    "vol_expansion",
    "volume_expansion",
    "signed_volume_proxy",
    "session_sin",
    "session_cos",
    "cost_r",
    "relative_tick",
)


def signal(symbol, bars, tick):
    bars = bars[-144:]
    if len(bars) != 144 or not isfinite(tick) or tick <= 0:
        return None
    for i, (t, o, h, l, c, v) in enumerate(bars):
        if (
            not all(map(isfinite, (t, o, h, l, c, v)))
            or t % 300
            or v < 0
            or not 0 < l <= min(o, c) <= max(o, c) <= h
        ):
            return None
        if i and (t - bars[i - 1][0] != 300 or abs(o / bars[i - 1][4] - 1) > 0.05):
            return None
    t, o, h, l, c, v = bars[-1]
    if v <= 0 or min(b[5] for b in bars[-3:]) <= 0:
        return None
    ranges = [max(a[4], b[2]) - min(a[4], b[3]) for a, b in zip(bars[-49:-1], bars[-48:])]
    atr = sum(ranges[-14:]) / 14
    if atr < max(6 * tick, c * 0.0012):
        return None
    base_volume = sum(b[5] for b in bars[-13:-1]) / 12
    if base_volume <= 0:
        return None
    prev = bars[-25:-1]
    mean = sum(b[4] for b in prev) / 24
    sigma = sqrt(sum((b[4] - mean) ** 2 for b in prev) / 24)
    z = (c - mean) / max(sigma, tick)
    f, m, hour, two = [c - bars[-n][1] for n in (1, 3, 12, 24)]
    state, persist, eff = regime(bars)
    if state in (-1, 1) and state * f > 0 and state * hour > 0:
        d = state
        style = "trend" if m * d > 0 else "pullback"
    elif state == 0 and abs(z) >= 1 and z * f < 0:
        d = 1 if f > 0 else -1
        style = "reversion"
    else:
        return None
    high = max(b[2] for b in prev)
    low = min(b[3] for b in prev)
    span = max(high - low, tick)
    vwap = sum((b[2] + b[3] + b[4]) * b[5] for b in prev) / (3 * sum(b[5] for b in prev))
    wick = (min(o, c) - l) - (h - max(o, c))
    volume = sum(b[5] for b in bars[-6:])
    pressure = sum(b[5] * (b[4] - b[1]) / max(b[2] - b[3], tick) for b in bars[-6:]) / volume
    angle = 2 * pi * ((t + 300) % 86400) / 86400
    dist = ceil(1.4 * atr / tick) * tick
    cost = cost_ratio(Signal(t + 300, symbol, d, dist, c, (tick / c,)))
    features = (
        d,
        int(style == "trend"),
        int(style == "pullback"),
        int(style == "reversion"),
        int(symbol in COINS),
        d * f / atr,
        d * m / atr,
        d * hour / atr,
        d * two / atr,
        d * eff,
        persist,
        atr / c,
        log1p(v / base_volume),
        (h - l) / atr,
        d * wick / atr,
        d * (2 * c - l - h) / max(h - l, tick),
        d * (c - vwap) / atr,
        d * z,
        (c - high if d > 0 else low - c) / atr,
        d * (2 * c - high - low) / span,
        sum(ranges[-6:]) / max(sum(ranges[-30:-6]) / 4, tick),
        log1p(volume / (6 * base_volume)),
        d * pressure,
        sin(angle),
        cos(angle),
        cost,
        tick / c,
    )
    return Signal(t + 300, symbol, d, dist, c, features)


def expected_net(model, s):
    if model["fields"] != list(FIELDS) or len(s.features) != len(FIELDS):
        raise ValueError("Incompatible V3.1 feature order")
    if not all(map(isfinite, s.features)):
        raise ValueError("Invalid inputs")
    x = [max(lo, min(hi, v)) for v, lo, hi in zip(s.features, model["lower"], model["upper"])]
    value = raw_value(model, x) * model["slope"] + model["intercept"]
    if not isfinite(value):
        raise ValueError("Invalid forecast")
    return value
