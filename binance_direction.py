"""Causal BTCUSDT direction features shared by live snapshots and exact-minute replay."""

from math import log, sqrt
from . import binance_events as index
from .signals import probability


def spot_features(rows):
    """Only closed one-minute spot bars, oldest first."""
    bars = rows[-30:]
    if len(bars) < 30 or any(y[0] - x[0] != 60 for x, y in zip(bars, bars[1:])):
        return None
    close = bars[-1][4]
    low = min(x[3] for x in bars)
    high = max(x[2] for x in bars)
    loc = (close - low) / (high - low) if high > low else 0.5
    volume = sum(x[6] for x in bars)
    if not volume:
        return None

    def flow(n):
        v = sum(x[6] for x in bars[-n:])
        return 2 * sum(x[7] for x in bars[-n:]) / v - 1 if v else 0.0

    return dict(
        asof=bars[-1][0] + 60,
        close=close,
        prev=bars[-11][4],
        location=loc,
        fast=flow(1),
        slow=flow(10),
        activity=30 * bars[-1][6] / volume,
    )


def features(prices, t, spot):
    """The newest allowed index open is t. The newest spot bar *ends* at t."""
    if not spot or spot["asof"] != t:
        return None
    base = index.features(prices, t)
    if base is None:
        return None
    steps = [log(prices[t - 60 * i] / prices[t - 60 * (i + 1)]) for i in range(10)]
    scale = max(1e-6, sqrt(sum(x * x for x in steps) / 10))
    relative = (log(spot["close"] / spot["prev"]) - sum(steps)) / scale
    loc = 2 * spot["location"] - 1
    # Odd features give equal treatment to symmetric rises and falls.
    return (
        *base,
        loc,
        loc**3,
        2 * spot["fast"],
        3 * spot["slow"],
        max(-3, min(3, relative)),
        base[0] * min(2, spot["activity"]),
        loc * min(2, scale * 1500),
        base[3] * abs(spot["slow"]),
    )


# Frozen before 2026-12-01 UTC. See validate_binance_direction.py.
VERSION = "spot-index-20261201"
TRAIN_END = 1796083200
WEIGHTS = (
    0.0,
    0.024418148727108027,
    0.006554472493797733,
    0.004749883434599803,
    -0.004339213110401066,
    0.005124201782652869,
    -0.02836637678382449,
    -0.0003207593696660102,
    -0.053096787310615394,
    -0.015245228153201862,
    0.014289238615323078,
    -0.030357109422113056,
    0.02636219203172237,
    -0.020610636141318864,
    -0.038661005936632444,
    0.0042617397318313295,
)


def estimate(prices, t, spot):
    if t < TRAIN_END:
        return None
    weights = WEIGHTS
    values = features(prices, t, spot)
    if values is None or len(weights) != len(values) + 1:
        return None
    return probability(weights, values)
