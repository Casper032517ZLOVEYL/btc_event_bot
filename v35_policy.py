"""Adaptive paper exits. All state is serializable and shared by replay and live."""

from dataclasses import dataclass
from math import ceil, floor, sqrt, isfinite
from .swap_paper import FEE, SLIP
from .v3_policy import Position, HORIZON
from .v34_policy import style

PLAN = "f1429d98e59176fc046a337a95f1a965a16e27339a28f6b64bc5803ef6410186"
TARGET = "adaptive_net_r"
MODE = "adaptive"
BASE = {"breakout": 2.25, "pullback": 2.0, "reclaim": 1.5}


@dataclass
class AdaptivePosition(Position):
    peak_gain: float = 0.0
    target: float = 0.0
    minute: int = -1
    highest: float = 0.0
    lowest: float = 0.0
    last_quote: float = 0.0
    vol_ratio: float = 1.0
    protected: bool = False
    last_time: float = 0.0
    complete: bool = False

    @classmethod
    def open(cls, s, entry, qty, spec, mode=MODE):
        if mode != MODE:
            raise ValueError("Invalid adaptive mode")
        p = super().open(s, entry, qty, spec, mode)
        p.target = p.price(BASE[style(s)] * s.distance)
        return p

    def price(self, gain):
        d = self.signal.side
        raw = (self.entry + d * gain) / self.tick
        return (ceil(raw - 1e-9) if d > 0 else floor(raw + 1e-9)) * self.tick

    def cover(self, multiplier):
        # Round through the taker fee on both legs, adverse execution and a tick buffer.
        d = self.signal.side
        f = FEE * multiplier
        required = self.entry * (1 + d * f) / (1 - d * f)
        trigger = (required + d * self.tick) / (1 - d * SLIP * multiplier)
        return self.price((trigger - self.entry) * d + self.tick)

    def tighten(self, level):
        if self.signal.side * (level - self.stop) > 0:
            self.stop = level

    def observe(self, now, high, low, close):
        minute = int((now - self.signal.at) // 60)
        risk = self.signal.distance
        if self.minute != minute:
            # Ignore the partial minute in which the position first opened, and gaps.
            if self.complete and minute == self.minute + 1 and now - self.last_time < 5:
                unit = max(self.tick, self.signal.anchor * self.signal.features[4] / sqrt(5))
                ratio = max(0.5, min(1.5, (self.highest - self.lowest) / unit))
                self.vol_ratio = 0.65 * self.vol_ratio + 0.35 * ratio
                base = BASE[style(self.signal)]
                decay = 0.4 * max(0, minute - 20) / 10
                self.target = self.price(
                    risk * max(1.25, min(2.75, base + 0.6 * (self.vol_ratio - 1) - decay))
                )
                self.tighten(self.price(-risk * min(1.0, max(0.65, self.vol_ratio))))
            self.complete = minute >= 1 and self.minute == minute - 1 and 0 < now - self.last_time < 5
            self.minute = minute
            self.highest = max(high, self.last_quote or high)
            self.lowest = min(low, self.last_quote or low)
        else:
            if now - self.last_time >= 5:
                self.complete = False
            self.highest = max(high, self.highest)
            self.lowest = min(low, self.lowest)
        self.last_quote = close
        self.last_time = now

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        if now < max(self.signal.at, self.last_time) or not all(
            isfinite(x) and x > 0 for x in (high, low, close, first)
        ):
            raise ValueError("Invalid exit observation")
        d = self.signal.side
        risk = self.signal.distance
        best, worst = (high, low) if d == 1 else (low, high)
        if d * (worst - self.stop) <= 0:
            hit = min(first, self.stop) if d > 0 else max(first, self.stop)
            return self.close_part(hit, self.left, multiplier), "移动保护" if self.protected else "止损"
        if force:
            return self.close_part(close, self.left, multiplier), force
        gain = (best - self.entry) * d
        if gain >= risk and self.left == self.qty and self.half:
            self.close_part(self.entry + d * risk, self.half, multiplier)
        if d * (best - self.target) >= 0:
            return self.close_part(self.target, self.left, multiplier), "动态止盈"
        if now >= self.signal.at + HORIZON * 300:
            return self.close_part(close, self.left, multiplier), "持仓超时"
        self.observe(now, high, low, close)
        self.peak_gain = max(self.peak_gain, gain)
        if self.peak_gain >= risk:
            self.tighten(self.price(self.peak_gain - risk))
        if self.peak_gain >= 0.75 * risk:
            floor_px = self.cover(multiplier)
            if (close - floor_px) * d >= self.tick:
                self.protected = True
                self.tighten(floor_px)
            if self.protected:
                gap = max(0.4, min(0.95, 0.7 * self.vol_ratio)) * risk
                self.tighten(self.price(self.peak_gain - gap))
        return None


def validated(report, model):
    from .v34_policy import validate_flow

    return validate_flow(report, model, TARGET, MODE, PLAN)
