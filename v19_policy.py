"""Frozen V16 entry refinement. No exit data or labels in the interface."""
from math import isfinite
from .v14_policy import include, FEATURES, COST
from .v16_policy import cost
from .v34_study import quote_ok

LIMIT = 0.25


def accepts(s, quote, lag, tick):
    include(s, "v11")
    if (lag not in (11, 12, 13) or s.at % 900 or not quote_ok(quote, s.at + lag)
            or not all(isfinite(x) and x > 0 for x in (s.anchor, s.distance, tick, *quote[1:3]))):
        raise ValueError("Invalid submission inputs")
    # These features are already signed in the intended trade direction.
    aligned = all(s.features[FEATURES.index(k)] > 0 for k in ("efficiency", "efficiency_1h", "btc_1h"))
    bid, ask = quote[1:3]
    budget = cost(max(s.anchor, ask), tick, ask - bid)
    return bool(aligned and s.features[COST] <= LIMIT and budget <= LIMIT * s.distance)
