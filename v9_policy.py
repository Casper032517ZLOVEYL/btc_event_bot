"""Closed-bar signal clocks for the paper comparison. Flow and risk stay on wall time."""

from dataclasses import replace
from math import ceil, isfinite
from . import v8_policy as base
from .v3_policy import regime

PLAN = "aa86bc34d4f1ab45e3427d696a068f2fbed9a78bb2a77c2ba8e15a566d3059c2"
HOLDS = {5: (30,), 15: (30, 60), 60: (30, 240), 240: (30, 240)}


def aggregate(rows, minutes):
    """Return bars indexed by their first timestamp. Discard partial boundary bars only."""
    n = minutes // 5
    span = minutes * 60
    if minutes not in HOLDS or not rows:
        raise ValueError("Missing or unsupported bar series")
    for i, row in enumerate(rows):
        at, o, h, l, c, v = row
        if (
            at % 300
            or at != rows[0][0] + 300 * i
            or not all(map(isfinite, row))
            or not 0 < l <= min(o, c) <= max(o, c) <= h
            or v < 0
        ):
            raise ValueError("Invalid or missing five minute bar")
    first = (-rows[0][0] % span) // 300
    result = []
    for i in range(first, len(rows) - n + 1, n):
        b = rows[i : i + n]
        result.append(
            (b[0][0], b[0][1], max(x[2] for x in b), min(x[3] for x in b), b[-1][4], sum(x[5] for x in b))
        )
    return result


def closed(series, at, span):
    if at % span or not series:
        return None
    stop = (at - series[0][0]) // span
    if stop < 144 or stop > len(series) or series[stop - 1][0] + span != at:
        return None
    return series[stop - 144 : stop]


class Clock:
    confirmed = staticmethod(base.confirmed)

    def __init__(self, minutes, histories):
        self.span = minutes * 60
        self.horizon = max(HOLDS[minutes]) * 60
        self.bars = {sym: aggregate(rows, minutes) for sym, rows in histories.items()}

    def quote_horizon(self, s):
        return self.horizon

    def context(self, sym, history, tick, histories, btc):
        at = history[-1][0] + 300
        b = closed(self.bars[sym], at, self.span)
        if not b:
            return None
        if b[-1][4] != history[-1][4]:
            raise ValueError("Mismatched close")
        if self.span == 300:
            return base.context(sym, history, tick, histories, btc)
        fast = base.validated(sym, history, tick, histories, btc)
        if not fast:
            return None
        seed, _, peers, _, _, _, _, avg, cap, market = fast
        if any(abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(b, b[1:])):
            return None
        atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(b[-15:-1], b[-14:])) / 14
        _, o, h, l, c, v = b[-1]
        if (
            not max(6 * tick, c * 0.0012) <= atr <= 0.02 * c
            or min(x[5] for x in b[-3:]) <= 0
            or h - l > 4 * max(sum(x[2] - x[3] for x in b[-49:-1]) / 48, tick)
        ):
            return None
        state, persist, eff = regime(b)
        seed = replace(seed, distance=ceil(1.4 * atr / tick) * tick)
        # Five-minute average and cap remain the denominators for 30s flow and entry size.
        return base.from_context(
            (seed, b, peers, atr, state, persist, eff, avg, cap, market),
            tick,
            sum(r[5] for r in b[-13:-1]) / 12,
        )
