"""V10. Hourly state, five-minute recross and asymmetric peer confirmation."""

from dataclasses import replace
from math import ceil, isfinite, log1p
from . import v9_policy as hourly, v8_policy as base
from .v3_policy import regime, adverse
from .v33_policy import enrich
from .v6_policy import ProtectedRunner, sizing
from .swap_paper import FEE

PLAN = "497085a9572bfcd85e8b7fdaef7b8145833d3157920c13d6b8f10b3da7bc4182"


def trend(b, tick):
    if len(b) != 144 or any(abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(b, b[1:])):
        return None
    atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(b[-15:-1], b[-14:])) / 14
    _, _, h, l, c, _ = b[-1]
    if (
        not max(6 * tick, c * 0.0012) <= atr <= 0.02 * c
        or min(x[5] for x in b[-3:]) <= 0
        or h - l > 4 * max(sum(x[2] - x[3] for x in b[-49:-1]) / 48, tick)
    ):
        return None
    d, persist, eff = regime(b)
    return (d, persist, eff, atr) if d in (-1, 1) else None


def recross(b, d, center, atr):
    _, o, h, l, c, _ = b[-1]
    return (
        min(r[3] for r in b[-3:]) <= center <= max(r[2] for r in b[-3:])
        and d * (b[-2][4] - center) <= 0
        and 0 < d * (c - center) <= 0.5 * atr
        and d * (c - o) > 0
    )


def asymmetric(s):
    if not base.accepted(s, {base.group(s): [1]}):
        return False

    # Peer, BTC and market features are already signed in the proposed direction.
    def f(k):
        return s.features[base.FEATURES.index(k)]

    if f("excess_1h") <= 0:
        return False
    if s.side == 1:
        return f("breadth_1h") > 0
    return f("btc_1h" if s.symbol in base.COINS else "median_1h") >= 0


class Clock(hourly.Clock):
    def __init__(self, histories):
        super().__init__(60, histories)
        self.horizon = 21600
        self.states = {}

    def context(self, sym, history, tick, histories, btc):
        at = history[-1][0] + 300
        stop = at // 3600 * 3600
        key = (sym, stop, tick)
        if key not in self.states:
            b = hourly.closed(self.bars[sym], stop, 3600)
            self.states[key] = (b, trend(b, tick) if b else None)
        b, state = self.states[key]
        if not state:
            return None
        d, persist, eff, atr = state
        window = b[-7:-1] if at == stop else b[-6:]
        center = sum(r[4] for r in window) / 6
        if not recross(history, d, center, atr):
            return None
        ctx = base.validated(sym, history, tick, histories, btc)
        if not ctx:
            return None
        seed, _, peers, _, _, _, _, avg, cap, market = ctx
        _, o, h, l, c, v = history[-1]
        if h <= l or history[-1 - (at - stop) // 300][4] != b[-1][4]:
            return None
        features = (
            1,
            d,
            d * eff,
            persist,
            atr / c,
            d * (c - history[-4][1]) / atr,
            d * (c - o) / atr,
            log1p(v / avg),
            avg,
            tick / c,
            d * (c - center) / atr,
            d * (2 * c - l - h) / (h - l),
            cap,
        )
        s = enrich(replace(seed, side=d, distance=ceil(1.4 * atr / tick) * tick, features=features), peers)
        if not s or s.features[base.FEATURES.index("efficiency_15m")] < -0.35:
            return None
        return s, persist, d * market


class Extended(ProtectedRunner):
    reviewed = False

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        if not force and not self.reviewed and now >= self.signal.at + 14400 and now < self.funding_cut:
            self.reviewed = True
            d = self.signal.side
            px = adverse(close, -d, self.tick, multiplier)
            net = self.net + self.left * ((px - self.entry) * d - (px + self.entry) * FEE * multiplier)
            if (net <= 0 or self.trend <= 0) and d * (close - self.stop) > 0:
                force = "四小时盈利或趋势不足"
        return super().advance(now, high, low, close, first, multiplier, force)


def open_position(e, mode, px, qty):
    if mode != "dynamic":
        return base.open_position(e, mode, px, qty)
    p = Extended.create(e.s, px, qty, e.spec, "hold240", e.calendar)
    p.timeout = min(21600, p.funding_cut - e.s.at)
    return p
