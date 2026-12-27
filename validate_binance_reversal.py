"""Rebuild the closed-minute BTC reversal prior. No order book, no entry fills."""

import argparse
from collections import defaultdict
import json
from pathlib import Path

from .binance_events import read_archives
from .binance_direction import spot_features
from .binance_wave import indicators, us_open
from .binance_reversal import classify, estimate, extreme, VERSION, PAYOUT, COST
from .validate_binance_direction import load_spot, timestamp


def examples(index, spot, start, end):
    # The alternate 450s boundaries land on half minutes. Never round their prices.
    for t in range(start, end - 600, 900):
        if us_open(t) or any(k not in index for k in range(t, t + 601, 60)) or index[t] == index[t + 600]:
            continue
        cutoff = t - 60
        rows = [spot[k] for k in range(cutoff - 240 * 60, cutoff, 60) if k in spot]
        if len(rows) != 240:
            continue
        raw = spot_features(rows)
        side = extreme(raw["location"]) if raw else None
        if not side:
            continue
        snap = indicators(rows)
        assert snap["asof"] == cutoff
        key, reason = classify(snap, side)
        yield key, reason, int((index[t + 600] > index[t]) == (side == "up"))


def train(index, spot, start, freeze):
    groups = defaultdict(lambda: [0, 0])
    for key, _, hit in examples(index, spot, start, freeze):
        groups[key][0] += hit
        groups[key][1] += 1
    return dict(version=VERSION, start=start, until=freeze, groups=dict(groups))


def diagnose(model, index, spot, end):
    stats = {k: [0, 0] for k in ("all_extremes", "confirmed_bars", "positive_ev")}
    for key, reason, hit in examples(index, spot, model["until"], end):
        p, ev = estimate(*model["groups"].get(key, (0, 0)))
        for name in stats:
            if name != "all_extremes" and reason:
                continue
            if name == "positive_ev" and (ev is None or ev <= 0):
                continue
            stats[name][0] += hit
            stats[name][1] += 1
    hits, n = stats["positive_ev"]
    return dict(stats, net_per_unit=round(hits * (1 + PAYOUT) - n * (1 + COST), 4) if n else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    idx, bars = read_archives(args.archives / "index"), load_spot(args.archives / "spot")
    prior = train(idx, bars, timestamp("2026-06-01"), timestamp("2026-12-01"))
    if not prior["groups"]:
        raise SystemExit("Missing calibration archive")
    print(
        "Index / spot bars",
        len(idx),
        len(bars),
        "Training extremes",
        sum(n for _, n in prior["groups"].values()),
    )
    print(
        "Dec 1–25 UTC diagnostic only, without depth/news or preview matching",
        diagnose(prior, idx, bars, timestamp("2026-12-26")),
    )
    args.output.write_text(json.dumps(prior, sort_keys=True, indent=2) + "\n")
