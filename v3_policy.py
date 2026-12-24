"""OKX V3 paper strategy. Inputs use completed bars and public prices only."""

from dataclasses import dataclass
from math import ceil, floor, log1p, isfinite
from statistics import mean

from .swap_paper import MAX_POSITIONS, FEE, SLIP, TIERS

HORIZON = 6
RISK = 0.0025
COOLDOWN = 1800
MAX_SIDE = 2
MODES = ("fixed", "trailing", "split")


def regime(bars):
    """Four-state Markov chain of non-overlapping rolling one-hour blocks."""
    states = []
    for i in range(0, 144, 12):
        block = bars[i : i + 12]
        path = abs(block[0][4] - block[0][1]) + sum(abs(b[4] - a[4]) for a, b in zip(block, block[1:]))
        move = block[-1][4] - block[0][1]
        efficiency = move / max(path, 1e-12)
        if abs(efficiency) >= 0.30:
            state = 1 if move > 0 else -1
        elif path > 0.025 * block[0][1]:
            state = 2  # volatile, no direction
        else:
            state = 0
        states.append(state)
    current = states[-1]
    following = [b for a, b in zip(states, states[1:]) if a == current]
    return current, (1 + following.count(current)) / (4 + len(following)), efficiency


@dataclass(frozen=True)
class Signal:
    at: int
    symbol: str
    side: int
    distance: float
    anchor: float
    features: tuple


def signal(symbol, bars, tick):
    bars = bars[-144:]
    if len(bars) != 144 or any(y[0] - x[0] != 300 for x, y in zip(bars, bars[1:])):
        return None
    # Reject discontinuities (e.g. rebased contracts) and empty reference windows.
    # Never infer a trend across a stale print or bridge it with forward-filled zeros.
    if tick <= 0 or any(b[4] <= 0 or b[5] < 0 or not all(map(isfinite, b)) for b in bars):
        return None
    if any(abs(b[1] / a[4] - 1) > 0.05 for a, b in zip(bars, bars[1:])):
        return None
    last = bars[-1]
    price = last[4]
    if price <= 0 or last[5] <= 0:
        return None
    h, m, f = [price - bars[-n][1] for n in (12, 3, 1)]
    if h * m <= 0 or m * f <= 0:
        return None
    side, persist, efficiency = regime(bars)
    if side not in (-1, 1) or side * f <= 0:
        return None
    atr = mean(max(a[4], b[2]) - min(a[4], b[3]) for a, b in zip(bars[-15:-1], bars[-14:]))
    if atr < max(6 * tick, price * 0.0012):
        return None
    volume = mean(b[5] for b in bars[-13:-1])
    if volume <= 0:
        return None
    distance = ceil(1.4 * atr / tick) * tick
    features = (
        side,
        abs(h) / atr,
        abs(m) / atr,
        abs(f) / atr,
        abs(efficiency),
        persist,
        atr / price,
        log1p(last[5] / max(volume, 1e-9)),
        (last[2] - last[3]) / atr,
        (price - bars[-24][1]) * side / atr,
        tick / price,
    )
    return Signal(last[0] + 300, symbol, side, distance, price, features)


def adverse(price, side, tick, multiplier=1):
    value = price * (1 + side * SLIP * multiplier) / tick
    return (ceil(value) if side > 0 else floor(value)) * tick


def size_for(s, entry, spec, equity, free, depth=float("inf")):
    leverage, mmr = TIERS.get(s.symbol, (5, 0.03))
    risk = s.distance + entry * (2 * FEE + SLIP) + spec["tickSz"]
    if risk >= entry * (1 / leverage - mmr):
        return 0
    unit = spec["ctVal"]
    budget = min(equity * RISK / risk, equity * 0.5 / entry, free / (entry * (1 / leverage + FEE)))
    lots = floor(min(budget / unit, depth) / spec["lotSz"]) * spec["lotSz"]
    return lots * unit if lots >= spec["minSz"] else 0


@dataclass
class Position:
    signal: Signal
    entry: float
    qty: float
    tick: float
    mode: str
    stop: float
    left: float
    half: float
    net: float = 0
    fees: float = 0

    @classmethod
    def open(cls, s, entry, qty, spec, mode):
        step = spec["lotSz"] * spec["ctVal"]
        half = floor(qty / (2 * step) + 1e-9) * step
        if half < spec["minSz"] * spec["ctVal"]:
            half = 0
        return cls(s, entry, qty, spec["tickSz"], mode, entry - s.side * s.distance, qty, half)

    def close_part(self, price, units, multiplier):
        px = adverse(price, -self.signal.side, self.tick, multiplier)
        fees = (self.entry + px) * FEE * multiplier * units
        self.net += (px - self.entry) * self.signal.side * units - fees
        self.fees += fees
        self.left -= units
        return px

    def advance(self, now, high, low, close, first, multiplier=1, force=None):
        """One quote or one bar. Stop wins ties. Updated stops apply on the next observation."""
        d = self.signal.side
        risk = self.signal.distance
        best, worst = (high, low) if d == 1 else (low, high)
        if d * (worst - self.stop) <= 0:
            hit = min(first, self.stop) if d > 0 else max(first, self.stop)
            return self.close_part(hit, self.left, multiplier), "止损"
        gain = (best - self.entry) * d
        if self.mode == "split" and gain >= risk and self.left == self.qty and self.half:
            self.close_part(self.entry + d * risk, self.half, multiplier)
        if gain >= 2 * risk:
            return self.close_part(self.entry + d * 2 * risk, self.left, multiplier), "止盈"
        if force or now >= self.signal.at + HORIZON * 300:
            return self.close_part(close, self.left, multiplier), force or "持仓超时"
        if self.mode != "fixed" and gain >= risk:
            proposed = best - d * risk
            if d * (proposed - self.stop) > 0:
                self.stop = proposed
        return None


class RiskLimits:
    def __init__(self):
        self.losses = 0
        self.resume = 0

    def settled(self, now, pnl):
        self.losses = self.losses + 1 if pnl < 0 else 0
        if self.losses >= 3:
            self.resume = now + COOLDOWN
            self.losses = 0

    def allowed(self, now, s, positions):
        return (
            now >= self.resume
            and len(positions) < MAX_POSITIONS
            and all(p.signal.symbol != s.symbol for p in positions)
            and sum(p.signal.side == s.side for p in positions) < MAX_SIDE
        )


def accept(summary):
    def good(w):
        return (
            w["trades"] > 0
            and w["pf"] is not None
            and all(isfinite(w[k]) for k in ("pf", "drawdown", "net", "stress_net"))
            and w["net"] > 0
            and w["pf"] > 1.3
            and 0 <= w["drawdown"] < 0.10
            and w["stress_net"] > 0
        )

    windows = summary["windows"]
    return bool(
        len(windows) >= 3
        and good(summary)
        and all(good(w) and w["start"] < w["end"] for w in windows)
        and all(a["end"] <= b["start"] for a, b in zip(windows, windows[1:]))
        and windows[-1]["end"] == summary["cutoff"]
        and summary["selection"][summary["choice"]]["stress_net"] > 0
    )


def score_to_trade(probability, gain, loss):
    # Calibration payoffs are in units of initial price risk, after costs.
    return probability * gain - (1 - probability) * loss


def entry_filter(s, entry, funding_at):
    return abs(entry - s.anchor) <= s.distance * 0.25 and funding_at > s.at + HORIZON * 300 + 60


def microstructure(s, row):
    """Reject stale or opposing live order flow. Never infer depth from candles."""
    if row.get("flow") is None or row.get("funding_rate") is None or not row.get("mark"):
        return False
    if min(row["bid_size"], row["ask_size"]) <= 0 or row["ask"] <= row["bid"]:
        return False
    imbalance = (row["bid_size"] - row["ask_size"]) / (row["bid_size"] + row["ask_size"])
    return (
        s.side * imbalance >= -0.5
        and s.side * row["flow"] >= 0
        and s.side * row["funding_rate"] <= 0.0005
        and row["ask"] - row["bid"] <= min(s.anchor * 0.0006, s.distance * 0.1)
    )


def raw_value(model, features):
    """Portable inference for a numeric LightGBM tree ensemble or a scaled linear fit."""

    if len(features) != model["width"] or not all(map(isfinite, features)):
        raise ValueError("Invalid V3 features")
    if "trees" in model:
        raw = 0.0
        for node in model["trees"]:
            while "leaf_value" not in node:
                if node["decision_type"] != "<=":
                    raise ValueError("Unsupported tree split")
                left = features[node["split_feature"]] <= node["threshold"]
                node = node["left_child" if left else "right_child"]
            raw += node["leaf_value"]
    else:
        raw = model["bias"] + sum((x - m) * w for x, m, w in zip(features, model["mean"], model["weights"]))
    return raw


def probability(model, features):
    from math import exp

    logit = raw_value(model, features) * model["slope"] + model["intercept"]
    return 1 / (1 + exp(-max(-700, min(700, logit))))


def cost_ratio(s):
    # Approximate spread, slippage and fee before the next bar opens, in units of stop distance.
    return 2 * (FEE + SLIP + s.features[-1]) * s.anchor / s.distance


def payoffs(table, s):
    from bisect import bisect_right

    return table["buckets"][bisect_right(table["edges"], cost_ratio(s))]


def evaluate_signal(model, s):
    p = probability(model, s.features)
    gain, loss = payoffs(model["payoffs"], s)
    return p, loss / (gain + loss), score_to_trade(p, gain, loss)
