"""Time-ordered V3.1 net return research. Never writes to an active ledger."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMRegressor

from .v31_factors import FIELDS, expected_net, signal
from .v3_policy import MODES, accept
from .v3_study import DAY, examples, replay, split
from .v3_history import ROOT, fetch, store

LAST = 1797638400
ENDS = (LAST - 56 * DAY, LAST - 28 * DAY, LAST)
PLAN = Path(__file__).with_name("OKX_V31_PLAN.md")
PLAN_HASH = "16c3b06635c4c83db9ac0ef91810266089952112e85ccde7fa9637526714541f"


def matrix(items, fields=FIELDS):
    x = np.asarray([e.s.features for e in items], dtype=float)
    if x.shape != (len(items), len(fields)) or not np.isfinite(x).all():
        raise ValueError("Invalid features")
    return x


def fit(train, calibration, mode, name, end, *, fields=FIELDS, predict=expected_net, target="net_r",
        small_sample_tree=False):
    # Both labels include stop, target, time exit, spread, commission and slippage.
    train_x = matrix(train, fields)
    lo, hi = np.quantile(train_x, [0.005, 0.995], axis=0)
    train_x = np.clip(train_x, lo, hi)
    cal_x = np.clip(matrix(calibration, fields), lo, hi)
    y = np.asarray([e.outcomes[mode] for e in train])
    observed = np.asarray([e.outcomes[mode] for e in calibration])
    if name == "ridge":
        reg = make_pipeline(StandardScaler(), Ridge(alpha=300.0))
    else:
        reg = LGBMRegressor(
            n_estimators=90,
            learning_rate=0.04,
            num_leaves=8,
            # Small specialist datasets need at least two possible leaves.
            min_child_samples=(
                min(120, max(10, len(train) // 8))
                if small_sample_tree or target in ("pullback_net_r", "context_net_r") else 120
            ),
            reg_lambda=8,
            random_state=17,
            verbosity=-1,
            n_jobs=2,
            deterministic=True,
            force_col_wise=True,
        )
    reg.fit(train_x, y)
    fitted = dict(
        version=3,
        target=target,
        mode=mode,
        choice=f"{name}-{mode}",
        cutoff=end,
        width=len(fields),
        fields=list(fields),
        lower=lo.tolist(),
        upper=hi.tolist(),
    )
    if name == "ridge":
        scale, linear = reg[0], reg[1]
        fitted.update(
            mean=scale.mean_.tolist(),
            weights=(linear.coef_ / scale.scale_).tolist(),
            bias=float(linear.intercept_),
        )
        predicted = reg.predict(cal_x)
    else:
        fitted["trees"] = [a["tree_structure"] for a in reg.booster_.dump_model()["tree_info"]]
        predicted = reg.booster_.predict(cal_x, num_threads=2)
    slope, intercept = calibration_line(predicted, observed)
    fitted.update(slope=slope, intercept=intercept)
    portable = [predict(fitted, e.s) for e in calibration]
    np.testing.assert_allclose(portable, slope * predicted + intercept, rtol=1e-10, atol=1e-10)
    return fitted


def calibration_line(predicted, observed):
    residual = predicted - predicted.mean()
    slope = float(
        np.clip(np.dot(residual, observed - observed.mean()) / (np.dot(residual, residual) + 1), 0, 1)
    )
    return slope, float(observed.mean() - slope * predicted.mean())


def style(s):
    return ("trend", "pullback", "reversion")[s.features[1:4].index(1)]


def evaluate(items, model, audit=None):
    if not items:
        raise ValueError("Empty evaluation segment")
    mode = model["mode"]
    scores = np.asarray([expected_net(model, e.s) for e in items])
    outcomes = np.asarray([e.outcomes[mode] for e in items])
    fills = []
    result = replay(items, scores, mode, audit=fills)
    stressed = replay(items, scores, mode, 2)
    lookup = {(e.s.symbol, e.s.at): (style(e.s), float(v)) for e, v in zip(items, scores)}
    for t in fills:
        t["style"], t["forecast_r"] = lookup[t["symbol"], t["opened"]]
    if audit is not None:
        audit.extend(fills)
    result.update(
        candidates=len(items),
        positive_ev=int(sum(scores > 0)),
        forecast_mean_r=float(scores.mean()),
        forecast_max_r=float(scores.max()),
        actual_mean_r=float(outcomes.mean()),
        mae_r=float(np.abs(scores - outcomes).mean()),
        stress_net=stressed["net"],
        stress_trades=stressed["trades"],
        category_counts=dict(Counter(style(e.s) for e in items)),
        by_style={},
    )
    for kind in ("trend", "pullback", "reversion"):
        subset = [t for t in fills if t["style"] == kind]
        result["by_style"][kind] = dict(
            trades=len(subset), wins=sum(t["net"] > 0 for t in subset), net=sum(t["net"] for t in subset)
        )
    return result


def select(items, end):
    train = split(items, end - 28 * DAY, end - 15 * DAY)
    calibration = split(items, end - 15 * DAY, end - 12 * DAY)
    selection = split(items, end - 12 * DAY, end - 9 * DAY)
    if min(map(len, (train, calibration, selection))) < 100:
        raise ValueError("Insufficient samples")
    models = {}
    results = {}
    for mode in MODES:
        for name in ("ridge", "lightgbm"):
            model = fit(train, calibration, mode, name, end)
            key = model["choice"]
            models[key] = model
            results[key] = evaluate(selection, model)
    active = [k for k, v in results.items() if v["trades"] > 0]
    choice = max(active or list(results), key=lambda k: (results[k]["stress_net"], results[k]["net"]))
    info = dict(
        train=len(train),
        calibration=len(calibration),
        selection_count=len(selection),
        selection=results,
        choice=choice,
        cutoff=end,
        plan=PLAN_HASH,
        version=3,
    )
    return models[choice], info


def study(end):
    if hashlib.sha256(PLAN.read_bytes()).hexdigest() != PLAN_HASH:
        raise ValueError("Study plan changed")
    folder = fetch(end)
    extra = fetch(end + 57600, 1) if end == LAST else None
    items, counts = examples(folder, signal, extra)
    target = ROOT / f"net-r-{end}"
    target.mkdir(exist_ok=True)
    model, report = select(items, end)
    store(target / "model.json", model)
    model = json.loads((target / "model.json").read_text())
    report["bars"] = counts
    report["windows"] = []
    for i in (9, 6, 3):
        start = end - i * DAY
        block = split(items, start, start + 3 * DAY)
        report["windows"].append(dict(start=start, end=start + 3 * DAY, **evaluate(block, model)))
    fills = []
    report.update(evaluate(split(items, end - 9 * DAY, end), model, fills))
    if extra:
        report["additional"] = evaluate(split(items, end, end + 57600), model)
    report["passed"] = accept(report)
    store(target / "report.json", report)
    store(target / "trades.json", fills)
    print(
        end,
        report["choice"],
        {
            k: report[k]
            for k in (
                "candidates",
                "positive_ev",
                "trades",
                "wins",
                "net",
                "stress_net",
                "drawdown",
                "passed",
            )
        },
        flush=True,
    )
    return report, model


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", type=int, required=True, choices=ENDS)
    study(ap.parse_args().end)
