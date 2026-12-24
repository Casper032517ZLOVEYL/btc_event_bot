"""Causal V4 signals and risk decisions shared by execution and replay."""

from dataclasses import dataclass, replace
from math import exp, floor
from .v34_policy import signal as setup, confirm, FIELDS
from .v33_policy import enrich
from .v3_policy import RISK, Position, RiskLimits, HORIZON
from .swap_paper import FEE, SLIP, TIERS

FEATURES = FIELDS[:-1] + ("minute_r", "btc_1h", "continuation", "cost_r", "weakening") + ("liquidity_cap",)
MAX_DD = 0.08
MAX_DAY = 0.02
PORTFOLIO_RISK = 0.015
SAME_SIDE_WAIT = 900


def posterior(bars):
    """Forward-only four-state HMM, fixed emission centers and transition prior.
    Observations are hourly path efficiency and range relative to price.
    """
    p = [0.25] * 4
    for i in range(0, 144, 12):
        block = bars[i : i + 12]
        path = sum(abs(r[4] - r[1]) for r in block)
        move = (block[-1][4] - block[0][1]) / max(path, 1e-12)
        move = max(-1.0, min(1.0, move))
        scale = min(3.0, path / block[0][1] / 0.015)
        raw = [
            (0.7 * q + 0.075) * exp(-0.5 * (((move - m) / 0.32) ** 2 + ((scale - v) / 0.8) ** 2))
            for q, (m, v) in zip(p, ((0.55, 1.0), (-0.55, 1.0), (0.0, 0.55), (0.0, 2.5)))
        ]
        total = sum(raw)
        p = [q / total for q in raw]
    return p


def context(sym, history, tick, histories, btc):
    s = setup(sym, history, tick)
    if s is None:
        return None
    s = enrich(s, histories)
    if (
        not s
        or len(btc) < 13
        or any(b[0] != s.at - 300 * (13 - i) or b[4] <= 0 for i, b in enumerate(btc[-13:]))
    ):
        return None
    # Rule route already rejects very narrow ATR and extreme unstructured moves.
    f = s.features
    prev = sum(r[2] - r[3] for r in history[-49:-1]) / 48
    if history[-1][2] - history[-1][3] > 4 * max(prev, tick) or f[4] > 0.02:
        return None
    if f[0] != 2 and f[FIELDS.index("efficiency_15m")] < -0.35:
        return None
    if f[0] == 2 and (max(r[2] for r in history[-12:]) - min(r[3] for r in history[-12:])) < 2 * s.distance:
        return None
    p = posterior(history[-144:])
    confidence = p[2 if f[0] == 2 else int(s.side < 0)]
    return s, confidence, s.side * (btc[-1][4] / btc[-13][4] - 1)


def confirmed(ctx, snapshots, buy, sell, previous, tick):
    s, confidence, btc = ctx
    s = confirm(s, snapshots, buy, sell)
    if (
        not s
        or previous is None
        or not 0 < (s.at - 50) * 1000 - previous[0] < 5000
        or not 0 < previous[1] < previous[2]
    ):
        return None
    # Change in mid over the last closed 60 seconds of L2, not a future candle.
    last = snapshots[-1]
    minute = s.side * (last[1] + last[2] - previous[1] - previous[2]) / (2 * s.distance)
    if minute < 0:
        return None
    cost = (2 * (FEE + SLIP) * s.anchor + last[2] - last[1] + 2 * tick) / s.distance
    weak = float(s.features[0] != 2 and s.features[FIELDS.index("efficiency_15m")] < 0.1)
    return replace(s, features=s.features[:-1] + (minute, btc, confidence, cost, weak, s.features[-1]))


def permitted(s, state):
    return state == "rule" or s.features[-4] >= 0.35


def risk_terms(s, px, tick, mult=1):
    maximum, mmr = TIERS.get(s.symbol, (5, 0.03))
    unit = s.distance + px * (2 * FEE + SLIP) * mult + tick
    # Preserve the old rejection even if reducing leverage makes the new position safer.
    if unit / px >= 1 / maximum - mmr:
        return None
    leverage = min(maximum, floor(1 / (mmr + 4 * unit / px)))
    return (unit, leverage, mmr) if leverage >= 1 else None


def sizing(s, px, spec, depth, equity, free, reserved, mult=1):
    terms = risk_terms(s, px, spec["tickSz"], mult)
    if not terms or min(equity, free, depth) <= 0:
        return None
    unit, lev, mmr = terms
    fraction = RISK * (0.5 if s.features[-2] else 1.0)
    budget = min(equity * fraction, equity * PORTFOLIO_RISK - reserved)
    qty = min(budget / unit, equity * 0.5 / px, free / (px * (1 / lev + mult * FEE)), depth * spec["ctVal"])
    lots = floor(qty / (spec["lotSz"] * spec["ctVal"])) * spec["lotSz"]
    if lots < spec["minSz"]:
        return None
    return lots * spec["ctVal"], lev, mmr, unit


class Limits(RiskLimits):
    def __init__(self):
        super().__init__()
        self.day = None
        self.peak = 1000.0
        self.paused = self.halted = False
        self.last = {}

    def observe(self, t, equity):
        day = (t + 28800) // 86400
        if day != self.day:
            self.day, self.base, self.paused = day, equity, False
        self.peak = max(self.peak, equity)
        self.paused |= equity <= self.base * (1 - MAX_DAY)
        self.halted |= equity <= self.peak * (1 - MAX_DD)

    def close(self, t, s, pnl):
        super().settled(t, pnl)
        self.last[s.symbol, s.side] = t

    def allowed(self, t, s, positions):
        return (
            not self.halted
            and not self.paused
            and t - self.last.get((s.symbol, s.side), -1e12) >= SAME_SIDE_WAIT
            and super().allowed(t, s, positions)
        )


@dataclass
class Runner(Position):
    peak_gain: float = 0.0
    recent: float = 0.0
    minute: int = -1
    trend: float = 0.0
    vol: float = 0.0
    timeout = HORIZON * 300

    @property
    def target(self):
        # First scale-out level. Beyond it the stop follows the high-water mark.
        return self.entry + 1.5 * self.signal.side * self.signal.distance

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        d = self.signal.side
        r = self.signal.distance
        if d * (close - self.stop) <= 0 or force:
            why = force or ("移动保护" if self.peak_gain >= 0.75 * r else "止损")
            return self.close_part(close, self.left, multiplier), why
        gain = d * (close - self.entry)
        if gain >= 1.5 * r and self.left == self.qty and self.half:
            self.close_part(self.entry + d * 1.5 * r, self.half, multiplier)
        if now >= self.signal.at + self.timeout:
            return self.close_part(close, self.left, multiplier), "持仓超时"
        minute = int((now - self.signal.at) // 60)
        if minute != self.minute:
            if self.recent:
                delta = d * (close - self.recent) / r
                self.trend = 0.55 * self.trend + 0.45 * delta
                self.vol = 0.7 * self.vol + 0.3 * abs(delta)
                if self.peak_gain >= 0.75 * r and delta < -0.45 and self.trend < -0.18:
                    return self.close_part(close, self.left, multiplier), "趋势反转"
            self.minute, self.recent = minute, close
        self.peak_gain = max(self.peak_gain, gain)
        if self.peak_gain >= 0.75 * r:
            gap = 1.15 if self.trend > 0 else 0.80
            if self.peak_gain >= 2 * r:
                gap = max(0.55, min(1.35, 0.55 + 2 * self.vol + max(0, self.trend)))
            proposed = self.entry + d * (self.peak_gain - r * gap)
            if d * (proposed - self.stop) > 0:
                self.stop = proposed
        return None
