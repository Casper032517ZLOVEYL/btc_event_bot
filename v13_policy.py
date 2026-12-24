"""Single frozen V11 entry filter. Input bars must end at the last closed hour."""

from math import isfinite
from .v4_policy import FEATURES
from .okx_swaps import COINS

STATES = ("up", "range", "down")
EXCESS = FEATURES.index("excess_4h")


def classify(hours, at):
    if at % 3600 or len(hours) != 24:
        raise ValueError("Need exactly 24 completed hourly bars")
    for i, row in enumerate(hours):
        if row[0] != at - (24 - i) * 3600 or not all(isfinite(x) and x > 0 for x in (row[1], row[4])):
            raise ValueError("Incomplete or future market state")
    prices = [hours[0][1]] + [x[4] for x in hours]
    path = sum(abs(b - a) for a, b in zip(prices, prices[1:]))
    change = prices[-1] - prices[0]
    if not path:
        return "range"
    return "up" if change >= 0.30 * path else "down" if change <= -0.30 * path else "range"


def accepts(s, state):
    if state not in STATES or s.at % 3600 or s.symbol not in COINS or s.side != -1:
        return False
    if len(s.features) != len(FEATURES) or not all(map(isfinite, s.features)) or s.features[0] != 1:
        return False
    # excess_4h is already multiplied by the signal direction.
    return state == "down" or (state == "range" and s.features[EXCESS] > 0)
