"""Frozen V11 paper overlay. No access to the future quote path."""

from math import isfinite
from .v6_policy import ProtectedRunner, sizing, COST, FEATURES
from .v3_policy import adverse
from .swap_paper import FEE
from .v4_policy import Runner

CASES = ("v11", "entry", "checkpoint", "combined", "fixed15", "fixed45", "fixed60")
CHECKEXIT = "延长前净收益不足"


def include(s, case):
    if case not in CASES:
        raise ValueError("Unknown rule")
    if (
        s.side != -1
        or len(s.features) != len(FEATURES)
        or s.features[0] != 1
        or not all(map(isfinite, s.features))
        or s.features[COST] < 0
    ):
        raise ValueError("Invalid V11 signal")
    return case not in ("entry", "combined") or s.features[COST] <= 0.25


class Review(ProtectedRunner):
    ask25 = None
    grace = False
    check_at = 1800
    adaptive = False

    def net_at(self, close, multiplier):
        px = adverse(close, -self.signal.side, self.tick, multiplier)
        return self.net + self.left * (
            (px - self.entry) * self.signal.side - (px + self.entry) * FEE * multiplier
        )

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        age = now - self.signal.at
        if not force and now >= self.funding_cut:
            force = "资金费前退出"
        if age == 1500:
            self.ask25 = close
        if not force and self.signal.side * (close - self.stop) > 0:
            if self.grace:
                net = self.net_at(close, multiplier)
                if net < -0.10 * self.qty * self.signal.distance:
                    force = "延长期间亏损超限"
                elif age >= 2700:
                    self.grace = False
                    if net <= 0:
                        force = CHECKEXIT
            elif not self.checked and age >= self.check_at and self.check_at < self.timeout:
                self.checked = True
                net = self.net_at(close, multiplier)
                if net <= 0:
                    if (
                        self.adaptive
                        and age == 1800
                        and self.ask25 is not None
                        and close < self.ask25
                        and net >= -0.10 * self.qty * self.signal.distance
                    ):
                        self.grace = True
                    else:
                        force = CHECKEXIT
        return Runner.advance(self, now, high, low, close, first, multiplier, force)


class Engine:
    sizing = staticmethod(sizing)

    def __init__(self, case):
        if case not in CASES:
            raise ValueError(case)
        self.case = case
        self.positions = {}

    def open_position(self, e, mode, px, qty):
        runner = ProtectedRunner if self.case in ("v11", "entry") else Review
        p = runner.create(e.s, px, qty, e.spec, mode, e.calendar)
        if self.case.startswith("fixed"):
            p.check_at = int(self.case[5:]) * 60
        if self.case in ("combined", "checkpoint"):
            p.adaptive = True
        self.positions[e.s.symbol, e.s.at] = p
        return p
