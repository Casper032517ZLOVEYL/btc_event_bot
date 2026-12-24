"""Chronological V3 simulation. One fixed fit, calibration and policy selection before three test windows."""

import argparse
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
import json
from statistics import mean
import time

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMClassifier

from .okx_swaps import SYMBOLS
from .swap_paper import TIERS, CAPITAL, FEE
from .v3_policy import (
    HORIZON,
    MODES,
    Position,
    RiskLimits,
    accept,
    adverse,
    signal,
    size_for,
    entry_filter,
    score_to_trade,
    cost_ratio,
    payoffs,
    evaluate_signal,
)
from .v3_history import fetch, store

DAY = 86400


@dataclass
class Example:
    s: object
    spec: dict
    entry: float
    qty: float
    future: list
    outcomes: dict


def examples(folder, make_signal=signal, extra=None):
    specs = json.loads((folder / "specs.json").read_text())
    funding = json.loads((folder / "funding.json").read_text())
    data = []
    counts = {}
    for sym in SYMBOLS.values():
        bars = json.loads((folder / (sym + ".json")).read_text())
        if (
            not bars
            or len(bars) != 28 * 288
            or any(b[0] != bars[0][0] + 300 * j for j, b in enumerate(bars))
        ):
            raise ValueError("Missing or unordered bars for " + sym)
        if bars[-1][0] + 300 != int(folder.name.split("-")[1]):
            raise ValueError("Inconsistent history cutoff")
        counts[sym] = len(bars)
        times = sorted(map(int, funding[sym]))
        if (
            not times
            or times[0] > bars[0][0]
            or times[-1] != bars[-1][0] + 300
            or any(b - a != 28800 for a, b in zip(times, times[1:]))
        ):
            raise ValueError("Funding schedule not verified on 8h grid for " + sym)
        if extra:
            extra_bars = json.loads((extra / (sym + ".json")).read_text())
            extra_times = sorted(map(int, json.loads((extra / "funding.json").read_text())[sym]))
            if not set(range(times[-1], times[-1] + 57601, 28800)).issubset(extra_times):
                raise ValueError("Unverified additional funding schedule")
            times.extend([t for t in extra_times if t > times[-1]])
            more = [b for b in extra_bars if b[0] > bars[-1][0]]
            if len(more) != 192 or any(b[0] != bars[-1][0] + (j + 1) * 300 for j, b in enumerate(more)):
                raise ValueError("Incomplete additional holdout")
            bars.extend(more)
            counts[sym] = len(bars)
        spec = specs[sym]
        tick = spec["tickSz"]
        for i in range(144, len(bars) - HORIZON + 1):
            s = make_signal(sym, bars[i - 144 : i], tick)
            if not s:
                continue
            future = bars[i : i + HORIZON]
            if any(row[0] != s.at + j * 300 for j, row in enumerate(future)):
                continue
            # Approximate half-spread plus slippage applied against the trade.
            entry = adverse(future[0][1] + s.side * tick, s.side, tick)
            j = bisect_right(times, s.at)
            if not j or not entry_filter(s, entry, times[j - 1] + 28800):
                continue
            qty = size_for(s, entry, spec, CAPITAL, CAPITAL)
            if not qty:
                continue
            item = Example(s, spec, entry, qty, future, {})
            for mode in MODES:
                p = Position.open(s, entry, qty, spec, mode)
                for bar in future:
                    if bar_step(p, bar, 1):
                        break
                item.outcomes[mode] = p.net / (qty * s.distance)
            data.append(item)
    return sorted(data, key=lambda e: (e.s.at, e.s.symbol)), counts


def bar_step(p, bar, multiplier):
    at, o, h, l, c, _ = bar
    offset = p.tick * p.signal.side
    return p.advance(at + 300, h - offset, l - offset, c - offset, o - offset, multiplier)


def raw(model, rows):
    x = np.asarray([r.s.features for r in rows])
    if isinstance(model, LGBMClassifier):
        return model.booster_.predict(x, raw_score=True, num_threads=2)
    return model.decision_function(x)


def fit(train, calibration, mode, name):
    if name == "logistic":
        model = make_pipeline(StandardScaler(), LogisticRegression(C=0.2, max_iter=400))
    else:
        model = LGBMClassifier(
            n_estimators=60,
            num_leaves=8,
            min_child_samples=80,
            learning_rate=0.04,
            reg_lambda=3,
            random_state=17,
            verbosity=-1,
            n_jobs=2,
            deterministic=True,
            force_col_wise=True,
        )
    y = [e.outcomes[mode] > 0 for e in train]
    model.fit(np.asarray([e.s.features for e in train]), y)
    returns = [e.outcomes[mode] for e in calibration]
    calibrator = LogisticRegression(C=1).fit(raw(model, calibration)[:, None], np.asarray(returns) > 0)
    gain = mean(v for v in returns if v > 0)
    loss = -mean(v for v in returns if v <= 0)
    # Quartile edges use only training rows. Shrink conditional payoffs toward
    # the calibration average by the equivalent of 50 observations on each side.
    edges = np.quantile([cost_ratio(e.s) for e in train], [0.25, 0.5, 0.75]).tolist()
    buckets = []
    for idx in range(4):
        vals = [v for e, v in zip(calibration, returns) if bisect_right(edges, cost_ratio(e.s)) == idx]
        pos = [v for v in vals if v > 0]
        neg = [-v for v in vals if v <= 0]
        buckets.append([(sum(pos) + 50 * gain) / (len(pos) + 50), (sum(neg) + 50 * loss) / (len(neg) + 50)])
    return model, calibrator, dict(edges=edges, buckets=buckets)


def predict(fitted, items):
    model, cal, table = fitted
    probability = cal.predict_proba(raw(model, items)[:, None])[:, 1]
    gain, loss = np.asarray([payoffs(table, e.s) for e in items]).T
    return score_to_trade(probability, gain, loss), probability


def split(items, start, end):
    return [e for e in items if start <= e.s.at and e.s.at + HORIZON * 300 < end]


def replay(items, scores, mode, multiplier=1, *, audit=None):
    """Process bars for held positions before accepting signals for the next bar."""
    candidates = defaultdict(list)
    for item, score in zip(items, scores):
        if score > 0:
            candidates[item.s.at].append((float(score), item))
    active = []
    limits = RiskLimits()
    balance = peak = CAPITAL
    max_dd = 0.0
    halted = False
    trades = []
    for at in range(items[0].s.at, items[-1].s.at + (HORIZON + 1) * 300, 300):
        remaining = []
        for p, e in active:
            bar = e.future[(at - p.signal.at) // 300 - 1]
            exit_event = bar_step(p, bar, multiplier)
            if exit_event:
                if audit is not None:
                    audit.append(
                        dict(
                            symbol=p.signal.symbol,
                            side=p.signal.side,
                            opened=p.signal.at,
                            closed=at,
                            entry=p.entry,
                            exit=exit_event[0],
                            reason=exit_event[1],
                            qty=p.qty,
                            fees=p.fees,
                            net=p.net,
                        )
                    )
                trades.append((at, p.net))
                balance += p.net
                limits.settled(at, p.net)
            else:
                remaining.append((p, e))
        active = remaining
        equity = balance
        margin = 0.0
        for p, e in active:
            c = e.future[(at - p.signal.at) // 300 - 1][4]
            px = adverse(c - p.tick * p.signal.side, -p.signal.side, p.tick, multiplier)
            equity += p.net + ((px - p.entry) * p.signal.side - (px + p.entry) * FEE * multiplier) * p.left
            margin += p.entry * p.left * (1 / TIERS.get(p.signal.symbol, (5, 0.03))[0] + FEE * multiplier)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        halted = halted or equity <= 0.8 * CAPITAL
        for score, e in sorted(candidates.get(at, ()), key=lambda x: -x[0]):
            s = e.s
            if not limits.allowed(at, s, [p for p, _ in active]) or halted:
                continue
            entry = adverse(
                e.future[0][1] + s.side * e.spec["tickSz"], s.side, e.spec["tickSz"], multiplier
            )
            qty = size_for(s, entry, e.spec, min(balance, equity), min(balance, equity) - margin)
            if qty <= 0:
                continue
            active.append((Position.open(s, entry, qty, e.spec, mode), e))
            margin += qty * entry * (1 / TIERS.get(s.symbol, (5, 0.03))[0] + FEE * multiplier)
    assert not active
    wins = sum(v > 0 for _, v in trades)
    gains = sum(max(0, v) for _, v in trades)
    losses = -sum(min(0, v) for _, v in trades)
    return dict(
        trades=len(trades),
        wins=wins,
        net=balance - CAPITAL,
        pf=gains / losses if losses else None,
        drawdown=max_dd,
    )


def metrics(items, mode, model):
    if not items:
        raise ValueError("Empty evaluation window")
    scores, probs = predict(model, items)
    actual = np.array([r.outcomes[mode] > 0 for r in items])
    summary = replay(items, scores, mode)
    gain, loss = np.asarray([payoffs(model[2], e.s) for e in items]).T
    summary.update(
        candidates=len(items),
        max_probability=float(max(probs)),
        breakeven_range=[float(min(loss / (loss + gain))), float(max(loss / (loss + gain)))],
        positive_ev=int(sum(scores > 0)),
        actual_fraction=float(actual.mean()),
        mean_probability=float(probs.mean()),
        brier=float(np.mean((probs - actual) ** 2)),
        stress_net=replay(items, scores, mode, 2)["net"],
    )
    return summary


def freeze(fitted, key, end, verify):
    model, cal, table = fitted
    result = dict(
        slope=float(cal.coef_[0, 0]),
        intercept=float(cal.intercept_[0]),
        width=len(verify[0].s.features),
        mode=key.split("-")[1],
        choice=key,
        cutoff=end,
        payoffs=table,
        version=3,
    )
    if isinstance(model, LGBMClassifier):
        result["trees"] = [t["tree_structure"] for t in model.booster_.dump_model()["tree_info"]]
    else:
        scale, reg = model.steps[0][1], model.steps[1][1]
        result.update(
            weights=(reg.coef_[0] / scale.scale_).tolist(),
            mean=scale.mean_.tolist(),
            bias=float(reg.intercept_[0]),
        )
    live = np.array([evaluate_signal(result, e.s) for e in verify])
    scores, probs = predict(fitted, verify)
    np.testing.assert_allclose(live[:, [0, 2]], np.column_stack([probs, scores]), atol=1e-10, rtol=1e-10)
    return result


def fit_and_test(folder, end):
    if folder.name != f"bars-{end}-28":
        raise ValueError("Unexpected study cutoff")
    items, counts = examples(folder)
    train = split(items, end - 28 * DAY, end - 15 * DAY)
    calibration = split(items, end - 15 * DAY, end - 12 * DAY)
    selection = split(items, end - 12 * DAY, end - 9 * DAY)
    if min(len(train), len(calibration), len(selection)) < 100:
        raise ValueError("Insufficient chronological data")
    comparison = {}
    models = {}
    for mode in MODES:
        for name in ("logistic", "lightgbm"):
            key = name + "-" + mode
            model = fit(train, calibration, mode, name)
            freeze(model, key, end, selection[:256])
            models[key] = model
            comparison[key] = metrics(selection, mode, model)
            print(key, comparison[key], flush=True)
    viable = [k for k, v in comparison.items() if v["trades"]]
    choice = max(
        viable or list(comparison), key=lambda k: (comparison[k]["stress_net"], comparison[k]["net"])
    )
    mode = choice.split("-")[1]
    model = models[choice]
    windows = []
    for i in (9, 6, 3):
        start = end - i * DAY
        test = split(items, start, start + 3 * DAY)
        windows.append(dict(start=start, end=start + 3 * DAY, **metrics(test, mode, model)))
    holdout = split(items, end - 9 * DAY, end)
    total = metrics(holdout, mode, model)
    total["without_ev_filter"] = replay(holdout, np.ones(len(holdout)), mode)
    total["without_ev_filter"]["stress_net"] = replay(holdout, np.ones(len(holdout)), mode, 2)["net"]
    total["selection_count"] = len(selection)
    total["execution"] = "5m OHLC, 1 tick each side, no historical depth, order flow or mark data"
    total.update(
        windows=windows,
        choice=choice,
        selection=comparison,
        train=len(train),
        calibration=len(calibration),
        bars=counts,
        cutoff=end,
        version=3,
    )
    total["passed"] = accept(total)
    return total, freeze(model, choice, end, holdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--end", type=int, default=int(time.time()) // DAY * DAY)
    args = parser.parse_args()
    folder = fetch(args.end)
    report, fitted = fit_and_test(folder, args.end)
    store(folder / "model.json", fitted)
    store(folder / "report.json", report)
    print(report)
