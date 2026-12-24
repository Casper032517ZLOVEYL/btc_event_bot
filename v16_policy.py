"""Quarter-hour failed rebound, using only information available before order submission."""

from dataclasses import replace
from math import ceil, isfinite, log1p
from statistics import median
from .v9_policy import closed
from .v5_policy import context as validated
from .v4_policy import FEATURES
from .v33_policy import enrich
from .v3_policy import regime
from .swap_paper import FEE, SLIP
from .v34_study import quote_ok

MULTIPLE = 3.0


def rebound(b):
    # Positive net move across the two bars immediately before the reversal.
    if len(b) != 144:
        return False
    c = b[-1][4]
    return b[-2][4] > b[-4][4] and c < min(b[-1][1], b[-2][4], b[-49][4])


def room(b):
    if len(b) != 144:
        raise ValueError("Need twelve hours of closed bars")
    ranges = [max(x[2] for x in b[j : j + 6]) - min(x[3] for x in b[j : j + 6]) for j in range(0, 144, 6)]
    return min(b[-1][4] - min(x[3] for x in b[:-3]), median(ranges))


def cost(anchor, tick, spread):
    if not all(isfinite(x) and x > 0 for x in (anchor, tick, spread)):
        raise ValueError("Invalid cost input")
    return 2 * (FEE + SLIP) * anchor + spread + 2 * tick


def ratio(s, space, tick, row, now):
    if not isfinite(space) or not quote_ok(row, now) or not 11 <= now - s.at <= 13:
        raise ValueError("Invalid pre-order quote")
    bid, ask = row[1:3]
    budget = cost(max(ask, s.anchor), tick, ask - bid)
    return float((space - max(0, s.anchor - ask)) / budget)


def context(clock, sym, b, tick, peers, btc):
    if not rebound(b):
        return None
    fast = validated(sym, b, tick, peers, btc)
    if not fast:
        return None
    seed, _, _, _, _, _, _, avg, cap, market = fast
    if seed.at % 900 or avg <= 0:
        return None
    hours = closed(clock.bars[sym], seed.at // 3600 * 3600, 3600)
    if not hours or any(abs(y[1] / x[4] - 1) > 0.05 for x, y in zip(hours, hours[1:])):
        return None
    atr = sum(max(x[4], y[2]) - min(x[4], y[3]) for x, y in zip(hours[-15:-1], hours[-14:])) / 14
    _, _, hi, lo, last, _ = hours[-1]
    if (
        not max(6 * tick, last * 0.0012) <= atr <= 0.02 * last
        or min(x[5] for x in hours[-3:]) <= 0
        or hi - lo > 4 * max(sum(x[2] - x[3] for x in hours[-49:-1]) / 48, tick)
    ):
        return None
    _, persist, eff = regime(hours)
    _, o, h, l, c, v = b[-1]
    if h <= l:
        return None
    f = (
        1,
        -1,
        -eff,
        persist,
        atr / c,
        (b[-4][4] - c) / atr,
        (o - c) / atr,
        log1p(v / avg),
        avg,
        tick / c,
        (b[-2][4] - c) / atr,
        (h + l - 2 * c) / (h - l),
        cap,
    )
    s = enrich(replace(seed, side=-1, distance=ceil(1.4 * atr / tick) * tick, features=f), peers)
    if not s or s.features[FEATURES.index("efficiency_15m")] < -0.35:
        return None
    return s, persist, -market
