"""Offline only. Replay exact BTC index boundaries against closed spot candles."""

import argparse
import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import binance_direction as direction
from . import binance_events as bn
from .binance_wave import candle

DAY = 86400


def timestamp(date):
    return int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp())


def load_spot(root):
    candles = {}
    for check in sorted(root.glob("*.sha")):
        name = f"BTCUSDT-1m-{check.stem}"
        raw = check.with_suffix(".zip").read_bytes()
        if check.read_text().split() != [hashlib.sha256(raw).hexdigest(), name + ".zip"]:
            raise ValueError(f"Bad checksum for {name}")
        with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(name + ".csv") as stream:
            for row in csv.reader(io.TextIOWrapper(stream)):
                at = int(row[0])
                if at % 60_000_000 or int(row[6]) != at + 59_999_999:
                    raise ValueError("Invalid spot microsecond candle")
                r = candle(at // 1000, *row[1:6], row[7], row[10])
                if candles.setdefault(r[0], r) != r:
                    raise ValueError("Conflicting spot data")
    return candles


def examples(prices, spot, begin, end):
    # 03:30 has no exact one-minute open. Never round or infer its label.
    for base in range(begin, end, 600):
        for start in (base, base + 420):
            t = start - 60
            if start + 600 >= end or any(s not in prices for s in range(start, start + 601, 60)):
                continue
            bars = [spot[s] for s in range(t - 1800, t, 60) if s in spot]
            x = direction.features(prices, t, direction.spot_features(bars))
            if x is None or prices[start] == prices[start + 600]:
                continue
            yield start, x, int(prices[start + 600] > prices[start])


def validation(ex, model):
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    times, features, labels = map(np.asarray, zip(*ex))
    baseline = np.array(model["weights"])
    if len(baseline) != 8:
        raise ValueError("Invalid baseline")
    folds = ["2026-09-28", "2026-10-19", "2026-11-09", "2026-12-01"]
    if model["valid_start"] > timestamp(folds[0]):
        raise ValueError("Baseline must be trained before first fold")
    specs = ("index", "expanding", "rolling60")

    def train(name, end):
        if name == "index":
            return baseline
        mask = times + 600 < end
        if name == "rolling60":
            mask &= times >= end - 60 * DAY
        # Fixed L2 penalty, no threshold search.
        fit = LogisticRegression(C=0.001, fit_intercept=False, tol=1e-9)
        fit.fit(features[mask], labels[mask])
        return np.r_[0.0, fit.coef_[0]]

    def evaluate(start, end, weights):
        mask = (times >= start) & (times + 600 < end)
        y = labels[mask]
        if not len(y):
            raise ValueError("No observations in evaluation window")
        x = features[mask, : len(weights) - 1]
        p = 1 / (1 + np.exp(-(x @ weights[1:] + weights[0])))
        correct = ((p > 0.5) == y) & (p != 0.5)
        return dict(
            samples=len(y),
            hits=int(correct.sum()),
            accuracy=float(correct.mean()),
            brier=float(np.mean((p - y) ** 2)),
        )

    cv = {}
    for left, right in zip(folds, folds[1:]):
        start = timestamp(left)
        cv[left] = {k: evaluate(start, timestamp(right), train(k, start)) for k in specs}
    scores = {k: float(np.mean([r[k]["brier"] for r in cv.values()])) for k in specs}
    candidate = min(specs[1:], key=scores.get)
    freeze = timestamp(folds[-1])
    weights = train(candidate, freeze)

    def paired(start, end):
        # Resample whole UTC days so overlapping ten-minute labels stay together.
        mask = (times >= start) & (times + 600 < end)
        x, y, t = features[mask], labels[mask], times[mask]
        a = x[:, :7] @ baseline[1:] + baseline[0]
        b = x @ weights[1:] + weights[0]
        valid = (a != 0) & (b != 0)
        t, y, a, b = t[valid], y[valid], a[valid], b[valid]
        ha, hb = (a > 0) == y, (b > 0) == y
        days, ids = np.unique(t // DAY, return_inverse=True)
        delta = hb.astype(int) - ha.astype(int)
        daily_delta = np.bincount(ids, weights=delta)
        counts = np.bincount(ids)
        ci = None
        if len(days) >= 10:
            indices = np.random.default_rng(113).integers(len(days), size=(10000, len(days)))
            changes = daily_delta[indices].sum(axis=1) / counts[indices].sum(axis=1)
            ci = np.quantile(changes, [0.025, 0.975]).tolist()
        return dict(
            samples=len(t),
            changed=int((ha != hb).sum()),
            gained=int((delta > 0).sum()),
            lost=int((delta < 0).sum()),
            delta=float(delta.mean()),
            day_block_95=ci,
            utc_days=len(days),
            by_offset={
                str(off): dict(
                    samples=int((t % 600 == off).sum()),
                    baseline_hits=int(ha[t % 600 == off].sum()),
                    candidate_hits=int(hb[t % 600 == off].sum()),
                )
                for off in (0, 420)
            },
        )

    results = {}
    for left, right in (("2026-12-01", "2026-12-25"), ("2026-12-25", "2026-12-26")):
        start, end = timestamp(left), timestamp(right)
        results[left] = {k: evaluate(start, end, w) for k, w in (("index", baseline), (candidate, weights))}
        results[left]["paired"] = paired(start, end)
    return dict(
        folds=cv,
        mean_brier=scores,
        candidate=candidate,
        trained_before=freeze,
        weights=weights.tolist(),
        retrospective_and_new_day=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, nargs="+", required=True)
    parser.add_argument("--spot", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    args = parser.parse_args()
    prices = {}
    for path in args.index:
        for t, p in bn.read_archives(path).items():
            if prices.setdefault(t, p) != p:
                raise ValueError("Conflicting archive prices")
    spot = load_spot(args.spot)
    rows = list(examples(prices, spot, timestamp("2026-06-01"), timestamp("2026-12-26")))
    results = validation(rows, bn.valid_model(json.loads(args.model.read_text())))
    print(
        json.dumps(
            dict(index_minutes=len(prices), spot_minutes=len(spot), rows=len(rows), **results), indent=2
        )
    )


if __name__ == "__main__":
    main()
