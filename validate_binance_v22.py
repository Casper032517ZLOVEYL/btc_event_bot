"""Reproducible V22 bar-only walk-forward audit. Never writes to a live/dashboard DB.

Periods
  main        2022 warm-up, 2023-2024 quarterly walk-forward (same windows as V21 audit)
  replication 2020 warm-up, 2021 quarterly walk-forward (same windows as V21 replication)
  unseen      2018 warm-up/training, 2019 four quarters, spot-open settlement proxy

All histories use labels that settled at least 30 minutes before a test quarter starts.
Group tables include every checked extreme (as the V21 audit did); only entries require
the reversal rule.  Model arms are refitted at each quarter boundary on past rows only
and choose their probability threshold on an inner time-split of the training rows.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from . import binance_reversal as rev
from . import binance_v21 as v21
from . import binance_v22 as v22
from .binance_direction import spot_features
from .binance_events import price
from .binance_wave import candle, indicators, us_open
from .validate_binance_direction import timestamp

DAY = 86400
GAP = 1800
DEFAULT_DATA = Path.home() / "Library/Application Support/BTCSignal/data"
V21_CACHE = DEFAULT_DATA / "binance-v21-20261227"
V22_CACHE = DEFAULT_DATA / "binance-v22-2019"

PERIODS = {
    "main": dict(begin=2022, end=2025, first=2023, stop=2025, cache="v21", proxy=False),
    "replication": dict(begin=2020, end=2022, first=2021, stop=2022, cache="v21", proxy=False),
    "unseen": dict(begin=2018, end=2020, first=2019, stop=2020, cache="v22", proxy=True),
}
OUTPUTS = {
    "main": "Binance-V22-audit.json",
    "replication": "Binance-V22-replication.json",
    "unseen": "Binance-V22-unseen.json",
}

# Model arms: probability threshold is chosen on an inner time split of the training
# rows only, then the model is refitted on all mature training rows.
THRESHOLDS = tuple(round(0.50 + 0.005 * i, 3) for i in range(0, 23))  # 0.50 .. 0.61
MODEL_MIN_INNER = 10
MODEL_MIN_TRAIN = 40


def monthly(roots, kind, label, coverage):
    """Checksum-verified month reader; mirrors validate_binance_v21.monthly."""
    folder = None
    for root in roots:
        if (root / kind / (label + ".zip")).exists():
            folder = root / kind
            break
    if folder is None:
        raise FileNotFoundError(f"{kind} {label}")
    path = folder / label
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
    """One row per 900s slot whose 30-minute spot location is in an extreme tail.

    With a spot-open proxy, ``index`` is the same month's spot opens; the settlement
    label is the spot open at t and t+600 instead of the futures index.
    """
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
        _, accel_reason = v21.classify(f, side)
        hit = int((p[-1] > p[0]) == (side == "up"))
        yield dict(
            t=t,
            key=key,
            base=reason is None,
            accel=accel_reason is None,
            hit=hit,
            side=side,
            reason=reason,
            accel_reason=accel_reason,
            feats=v22.features(f, side),
        )


def data(cache, proxy, begin, end, coverage):
    roots = [cache] if proxy else [cache / "older", cache]
    spot = {}
    for year in range(begin, end):
        for month in range(1, 13):
            label = f"{year}-{month:02d}"
            left = timestamp(label + "-01")
            right = timestamp(f"{year + (month == 12)}-{month % 12 + 1:02}-01")
            index = {}
            if proxy:
                for t, row in monthly(roots, "spot", label, coverage):
                    if not left <= t < right or t in spot:
                        raise ValueError(f"duplicate or misfiled spot {t}")
                    spot[t] = row
                index = {k: row[1] for k, row in spot.items() if left <= k < right}
            else:
                for kind, dst in (("spot", spot), ("index", index)):
                    for t, row in monthly(roots, kind, label, coverage):
                        if not left <= t < right or t in dst:
                            raise ValueError(f"duplicate or misfiled {kind} {t}")
                        dst[t] = row
            yield from observations(spot, index, left, right, coverage)
            spot = {t: b for t, b in spot.items() if t >= right - 241 * 60}


def history(rows, left, cutoff, acceleration):
    """Mature labels only: t + 600 < cutoff. Includes rule-rejected extremes (V21 style)."""
    result = defaultdict(lambda: [0, 0])
    for r in rows:
        if left <= r["t"] and r["t"] + 600 < cutoff and (not acceleration or r["accel"]):
            result[r["key"]][0] += r["hit"]
            result[r["key"]][1] += 1
    return dict(result)


def quarters(first, stop):
    edges = [timestamp(f"{y}-{m:02d}-01") for y in range(first, stop) for m in (1, 4, 7, 10)] + [
        timestamp(f"{stop}-01-01")
    ]
    return list(zip(edges, edges[1:]))


def _estimator(kind):
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    if kind == "logit":
        return make_pipeline(StandardScaler(), LogisticRegression(C=0.3, max_iter=2000))
    return HistGradientBoostingClassifier(
        max_iter=120,
        max_depth=2,
        learning_rate=0.06,
        min_samples_leaf=20,
        l2_regularization=1.0,
        random_state=0,
    )


def fit_model(rows, train_end, kind):
    """Fit on rows whose labels matured before train_end; choose threshold inside training."""
    import numpy as np

    train = [r for r in rows if r["t"] + 600 < train_end and (r["base"] if kind == "logit" else True)]
    if len(train) < MODEL_MIN_TRAIN:
        return None, None
    X = np.asarray([r["feats"] for r in train], dtype=float)
    y = np.asarray([r["hit"] for r in train], dtype=int)
    cut = max(1, int(len(train) * 0.7))
    threshold = v22.BREAKEVEN
    if 0 < cut < len(train):
        try:
            inner = _estimator(kind)
            inner.fit(X[:cut], y[:cut])
            prob = inner.predict_proba(X[cut:])[:, 1]
            best = None
            for t in THRESHOLDS:
                picked = prob >= t
                n = int(picked.sum())
                if n < MODEL_MIN_INNER:
                    continue
                m = v22.metrics([int(v) for v in y[cut:][picked]])
                if m["stress"] > 0 and (best is None or m["net"] > best[1]):
                    best = (t, m["net"])
            if best:
                threshold = best[0]
        except (ValueError, FloatingPointError):
            threshold = v22.BREAKEVEN
    model = _estimator(kind)
    model.fit(X, y)
    return threshold, model


def predict(model, rows):
    import numpy as np

    if not rows:
        return []
    X = np.asarray([r["feats"] for r in rows], dtype=float)
    return [float(x) for x in model.predict_proba(X)[:, 1]]


def walk_forward(rows, first, stop, arms=tuple(v22.ARMS)):
    """Quarterly walk-forward with expanding/rolling history and strictly causal models."""
    overall = {arm: [] for arm in arms}
    quarter_nets = {arm: [] for arm in arms}
    folds = []
    for start, end in quarters(first, stop):
        cutoff = start - GAP
        test = [r for r in rows if start <= r["t"] < end - 600 and r["base"]]
        fold = dict(start=start, end=end, arms={}, thresholds={})
        for arm in arms:
            spec = v22.ARMS[arm]
            if arm in v22.MODEL_ARMS:
                threshold, model = fit_model(rows, cutoff, v22.MODEL_KINDS[arm])
                fold["thresholds"][arm] = threshold
                prob = predict(model, test) if model is not None else []
                taken = [p >= threshold for p in prob] if model is not None else [False] * len(test)
            else:
                groups = history(rows, v22.history_window(arm, start), cutoff, spec["acceleration"])
                taken = []
                for r in test:
                    if spec["acceleration"] and not r["accel"]:
                        taken.append(False)
                        continue
                    ok, _, _ = v22.decide(arm, groups, r["key"])
                    taken.append(ok)
            hits = [r["hit"] for r, ok in zip(test, taken) if ok]
            m = v22.metrics(hits)
            fold["arms"][arm] = m
            quarter_nets[arm].append(m["net"])
            overall[arm].extend(hits)
        folds.append(fold)
    stats = {arm: v22.metrics(overall[arm]) for arm in arms}
    gate_map = {arm: v22.gates(stats["original"], stats[arm], quarter_nets[arm]) for arm in arms}
    return dict(
        arms=stats,
        quarter_nets={arm: [round(x, 6) for x in values] for arm, values in quarter_nets.items()},
        gates=gate_map,
        folds=folds,
    )


def run_period(name, v21_cache=V21_CACHE, v22_cache=V22_CACHE):
    spec = PERIODS[name]
    cache = Path(v21_cache if spec["cache"] == "v21" else v22_cache)
    coverage = Counter()
    rows = list(data(cache, spec["proxy"], spec["begin"], spec["end"], coverage))
    result = dict(
        version=v22.VERSION,
        historical_only=True,
        period=name,
        settlement="spot_open_proxy_not_index" if spec["proxy"] else "index_open",
        approximation=(
            "No 2019 Binance futures index monthly archive exists (index starts 2020-01). "
            "2019 is settled on BTCUSDT spot 1m opens at t and t+600; this is a labelled "
            "approximation, not an index settlement, and no index series is fabricated."
        )
        if spec["proxy"]
        else None,
        coverage=dict(coverage),
        extremes=len(rows),
        embargo=GAP,
        first=spec["first"],
        stop=spec["stop"],
        lookback_days=v22.ROLLING_DAYS,
        arm_specs=v22.ARMS,
        **walk_forward(rows, spec["first"], spec["stop"]),
    )
    primary = dict(arm=v22.PRIMARY, passed=all(result["gates"][v22.PRIMARY].values()))
    result["primary"] = primary
    return result


def summarize(periods):
    combined = v22.combined(periods)
    return dict(
        version=v22.VERSION,
        primary=v22.PRIMARY,
        passed=bool(combined[v22.PRIMARY]["passed"]),
        periods={
            name: dict(
                first=res["first"],
                stop=res["stop"],
                settlement=res["settlement"],
                extremes=res["extremes"],
                coverage=res["coverage"],
                gates=res["gates"],
                primary=res["primary"],
            )
            for name, res in periods.items()
        },
        arms=combined,
        note=(
            "Per-period gates compare each arm with the original rule on accuracy, net, loss "
            "total, max drawdown, positive stress net and >=2 profitable quarters. The "
            "opportunity gate requires strictly more entries than V21 over all tested periods."
        ),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="run main, replication and unseen")
    parser.add_argument("--period", choices=sorted(PERIODS))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--outdir", type=Path, default=Path(__file__).parent / "output")
    parser.add_argument("--v21-cache", type=Path, default=V21_CACHE)
    parser.add_argument("--v22-cache", type=Path, default=V22_CACHE)
    opt = parser.parse_args(argv)
    if opt.all:
        results = {}
        for name in ("main", "replication", "unseen"):
            results[name] = run_period(name, opt.v21_cache, opt.v22_cache)
            (opt.outdir / OUTPUTS[name]).write_text(
                json.dumps(results[name], indent=2, allow_nan=False) + "\n"
            )
            print(name, results[name]["coverage"], "extremes", results[name]["extremes"])
        summary = summarize(results)
        (opt.outdir / "Binance-V22-summary.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False) + "\n"
        )
        print("PRIMARY", v22.PRIMARY, "passed", summary["passed"])
        for arm, entry in summary["arms"].items():
            print(f"  {arm:18s} entries={entry['entries']:4d} all_gates={entry['all_gates']} opp={entry['opportunities']} passed={entry['passed']}")
        return 0
    if not opt.period or not opt.output:
        parser.error("use --all, or --period and --output")
    result = run_period(opt.period, opt.v21_cache, opt.v22_cache)
    opt.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(opt.period, result["coverage"], "extremes", result["extremes"])
    for arm, stats in result["arms"].items():
        print(f"  {arm:18s}", stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
