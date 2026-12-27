"""Reproducible bar-only walk-forward audit. Never writes to a dashboard DB."""

from __future__ import annotations
import argparse
import csv
import hashlib
import io
import json
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from . import binance_reversal as rev, binance_v21 as v21
from .binance_wave import indicators, candle, us_open
from .binance_direction import spot_features
from .binance_events import price
from .validate_binance_direction import timestamp

DAY = 86400
GAP = 1800


def monthly(folder, kind, label, coverage):
    """Handle headerless index files and pre-2025 millisecond cash market bars."""
    path = folder / kind / label
    name = "BTCUSDT-1m-" + label
    data = path.with_suffix(".zip").read_bytes()
    if path.with_suffix(".sha").read_text().split() != [hashlib.sha256(data).hexdigest(), name + ".zip"]:
        raise ValueError(f"checksum mismatch {kind} {label}")
    with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(name + ".csv") as stream:
        for line, row in enumerate(csv.reader(io.TextIOWrapper(stream, encoding="utf-8-sig"))):
            if line == 0 and row[0] == "open_time":
                continue
            raw = int(row[0])
            scale = 1_000_000 if raw >= 10**15 else 1000
            if raw % (scale * 60) or int(row[6]) != raw + scale * 60 - 1:
                coverage[f"invalid_{kind}"] += 1
                continue
            t = raw // scale
            if kind == "index":
                if int(row[8]) == 60:
                    yield t, price(row[1])
            else:
                yield t, candle(t * 1000, *row[1:6], row[7], row[10])


def observations(spot, index, begin, end, coverage):
    for t in range(begin, end, 900):
        if us_open(t):
            continue
        coverage["slots"] += 1
        a = t - 60
        try:
            rows = [spot[k] for k in range(a - 240 * 60, a, 60)]
            p = [index[k] for k in range(t, t + 601, 60)]
        except KeyError:
            coverage["missing"] += 1
            continue
        if p[0] == p[-1]:
            coverage["ties"] += 1
            continue
        raw = spot_features(rows)
        side = rev.extreme(raw["location"]) if raw else None
        if not side:
            continue
        f = indicators(rows)
        assert f["asof"] == a
        key, reason = rev.classify(f, side)
        ok = v21.classify(f, side)[1] is None
        yield t, key, reason is None, ok, int((p[-1] > p[0]) == (side == "up"))


def data(folder, begin, end, coverage):
    spot = {}
    for year in range(begin, end):
        for month in range(1, 13):
            label = f"{year}-{month:02}"
            left = timestamp(label + "-01")
            right = timestamp(f"{year+(month==12)}-{month%12+1:02}-01")
            index = {}
            for kind, dst in (("spot", spot), ("index", index)):
                for t, row in monthly(folder, kind, label, coverage):
                    if not left <= t < right or t in dst:
                        raise ValueError(f"duplicate or misfiled {kind} {t}")
                    dst[t] = row
            yield from observations(spot, index, left, right, coverage)
            spot = {t: b for t, b in spot.items() if t >= right - 241 * 60}


def groups(rows, left, cutoff, trial):
    result = defaultdict(lambda: [0, 0])
    for t, key, _, ok, hit in rows:
        if left <= t and t + 600 < cutoff and (not trial or ok):
            result[key][0] += hit
            result[key][1] += 1
    return dict(result)


def audit(rows, rolling=False, first=2023, stop=2025):
    folds, overall = [], {key: [] for key in ("base", "candidate", "confirmed", "accelerating")}
    edges = [timestamp(f"{y}-{m:02}-01") for y in range(first, stop) for m in (1, 4, 7, 10)] + [
        timestamp(f"{stop}-01-01")
    ]
    for start, end in zip(edges, edges[1:]):
        left = start - 365 * DAY if rolling else 0
        history = [groups(rows, left, start - GAP, trial) for trial in (False, True)]
        values = {key: [] for key in overall}
        brier = [[], []]
        reasons = Counter()
        for t, key, base, ok, hit in rows:
            if not start <= t < end - 600 or not base:
                continue
            values["confirmed"].append(hit)
            p, ev = rev.estimate(*history[0].get(key, (0, 0)))
            if ev is not None and ev > 0:
                values["base"].append(hit)
            if ok:
                values["accelerating"].append(hit)
                q, ev2 = v21.estimate(history[1], key)
                if ev2 is not None and ev2 > 0:
                    values["candidate"].append(hit)
                else:
                    reasons["samples" if ev2 is None else "ev"] += 1
                if p is not None and q is not None:
                    for errors, prob in zip(brier, (p, q)):
                        errors.append((hit - prob) ** 2)
        folds.append(
            dict(
                start=start,
                end=end,
                rejected=dict(reasons),
                brier_pairs=len(brier[0]),
                brier=[sum(x) / len(x) if x else None for x in brier],
                **{k: v21.metrics(v) for k, v in values.items()},
            )
        )
        for k in values:
            overall[k].extend(values[k])
    stats = {k: v21.metrics(v) for k, v in overall.items()}
    checks = v21.compare(stats["base"], stats["candidate"])
    checks["quarters"] = sum(f["candidate"]["net"] > 0 for f in folds) >= 2
    return dict(**stats, folds=folds, checks=checks, passed=all(checks.values()))


def build_prior(earlier, recent):
    """Known development labels only. Do not append the historical audit period."""
    from .binance_events import read_archives
    from .validate_binance_direction import load_spot

    coverage = Counter()
    middle = timestamp("2026-06-01")
    start, end = timestamp("2025-01-01"), timestamp("2026-12-26")
    rows = []
    for folder, left, right in ((earlier, start, middle), (recent, middle, end)):
        rows.extend(
            observations(load_spot(folder / "spot"), read_archives(folder / "index"), left, right, coverage)
        )
    return dict(
        version=v21.VERSION,
        start=start,
        until=end,
        groups=groups(rows, start, end, True),
        coverage=dict(coverage),
    )


if __name__ == "__main__":
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("archives", type=Path)
    arg.add_argument("output", type=Path)
    arg.add_argument("--replication", action="store_true")
    opt = arg.parse_args()
    first, stop = (2021, 2022) if opt.replication else (2023, 2025)
    coverage = Counter()
    rows = list(data(opt.archives, first - 1, stop, coverage))
    result = dict(
        version=v21.VERSION,
        historical_only=True,
        coverage=dict(coverage),
        extremes=len(rows),
        embargo=GAP,
        first=first,
        stop=stop,
        expanding=audit(rows, False, first, stop),
        rolling=audit(rows, True, first, stop),
    )
    opt.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(coverage, len(rows))
    for k in ("expanding", "rolling"):
        print(k, {j: v for j, v in result[k].items() if j != "folds"})
