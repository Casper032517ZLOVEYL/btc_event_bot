"""Explain rejected V11 limit orders on development data without changing matching."""

from collections import Counter
from . import v15_replay as v
from .v3_policy import entry_filter
from .v4_replay import order, quote_ok


def classify(e, mult):
    s = e.s
    if s.side != -1:
        raise ValueError("Expected a short entry")
    first = e.quotes[e.lag - 1]
    if not quote_ok(first, s.at + e.lag):
        raise ValueError("Invalid initial quote")
    price = float(first[2])
    if not entry_filter(s, price, e.calendar):
        return "entry_limit"
    if order(e, "limit", mult):
        return "crossed"
    touch = False
    for lag in range(e.lag + 1, e.lag + 31):
        row = e.quotes[lag - 1]
        if not quote_ok(row, s.at + lag):
            return "quote_gap"
        touch |= bool(row[1] >= price)
    return "insufficient_cross" if touch else "never_reached"


def audit(dev):
    v.verify_dev(dev)
    counts = {}
    for k in ("v11", "confirmed30"):
        for mult in (1, 2, 3):
            counts[k, mult] = Counter()
    for i, pair in enumerate(v.r.PERIODS):
        events, _, sha = v.r.cache.panel(*pair)
        for k in ("v11", "confirmed30"):
            p = dev["results"][k][i]
            rows = [e for e in v.r.partition(events, *pair, 240) if k == "v11" or v.confirmed(e.s)]
            if p["cache"] != sha or p["metrics"]["signals"] != len(rows):
                raise ValueError("Execution inputs have changed")
            for mult, prefix in ((1, ""), (2, "stress_"), (3, "triple_")):
                reasons = Counter(classify(e, mult) for e in rows)
                fills = p["metrics"][prefix + "trades"]
                if reasons["crossed"] < fills or (
                    mult == 1
                    and len(rows) - reasons["crossed"] != p["metrics"]["skips"].get("unfilled", 0)
                ):
                    raise ValueError("Execution reasons do not reconcile")
                reasons["filled"] = fills
                counts[k, mult].update(reasons)
    return counts
