"""Frozen development screen, one selected strategy, and chronological verification."""

import hashlib
import json
from itertools import product
from pathlib import Path
from collections import Counter
import time
from .v4_collect import SYMS, jobs
from .v4_models import train_model, score_events
from .v4_policy import FEATURES, MAX_DD
from .v4_replay import generate, label, simulate
from .v34_data import START, END, DAY, UNIVERSE
from .v3_study import split
from .v3_history import store
from .v4_frozen import freeze, identity
from .v4_report import publish

PLAN = "d3bf01201a063fdc4af6857136e46f7026df6e873cf25ebb574707f18065c726"
OUT = Path(__file__).resolve().parents[1] / "output"
CAL = START + 13 * DAY
SELECT = CAL + 3 * DAY
TEST = SELECT + 3 * DAY
KEYS = list(product(("market", "limit"), ("split", "runner")))
VARIANTS = list(product(KEYS, ("rule", "markov"), ("linear", "tree", "meta")))
DROPS = {
    "btc": ("btc_1h",),
    "peers": tuple(k for k in FEATURES if k.startswith(("rank_", "excess_", "median_", "breadth_"))),
    "flow": ("signed_flow", "activity", "pressure"),
    "minute": ("minute_r",),
}


def labels(rows, keys):
    for e in rows:
        for key in keys:
            if key not in e.outcomes:
                e.outcomes[key] = label(e, *key)


def fit(train, cal, variant, drop=()):
    key, state, family = variant
    models = {}
    diag = {}
    for asset in ("coin", "equity"):
        model, diag[asset] = train_model(train, cal, key, asset, state, family != "linear", drop)
        if model is not None:
            models[asset] = model
    return models, diag


def evaluate(rows, models, variant):
    key, state, family = variant
    scored = score_events(models, rows, state, family == "meta")
    m, trades = simulate(scored, *key, 1)
    stress, _ = simulate(scored, *key, 2)
    m.update(
        scored=len(scored),
        candidates=len(rows),
        stress_net=stress["net"],
        stress_trades=stress["trades"],
        stress_flags=stress["flags"],
        stress_dd=stress["drawdown"],
    )
    return m, trades


def usable(m):
    return (
        m["trades"] > 0
        and m["net"] > 0
        and m["stress_net"] > 0
        and m["stress_trades"] > 0
        and not m["flags"]
        and not m["stress_flags"]
        and max(m["drawdown"], m["stress_dd"]) < MAX_DD
    )


def good(m):
    return usable(m) and m["pf"] is not None and m["pf"] > 1.3


def target(m):
    return (
        good(m)
        and m["trades"] >= 300
        and m["win_rate"] >= 0.5
        and (m["payoff"] or 0) >= 1.5
        and m["avg_net"] > 0
    )


def name(variant):
    key, state, family = variant
    return "-".join((*key, state, family))


def screen(data):
    train = split(data, START, CAL)
    cal = split(data, CAL, SELECT)
    rows = split(data, SELECT, TEST)
    labels(train + cal, KEYS)
    results = {}
    candidates = []
    cache = {}
    for v in VARIANTS:
        tag = v[:2] + (v[2] != "linear",)
        if tag not in cache:
            cache[tag] = fit(train, cal, v)
        models, diag = cache[tag]
        m, _ = evaluate(rows, models, v)
        status = (
            "校准未通过"
            if not models
            else "无成交" if not m["trades"] else "收益或风控未通过" if not usable(m) else "可比较"
        )
        results[name(v)] = dict(calibration=diag, selection=m, status=status)
        if usable(m):
            candidates.append((m["stress_net"], v, models))
    chosen = max(candidates, key=lambda x: x[0]) if candidates else None
    # Ablations never enter the candidate pool.
    base = (("market", "runner"), "rule", "meta")
    ablation = {"full": results[name(base)]["selection"]}
    for group, fields in DROPS.items():
        models, _ = fit(train, cal, base, fields)
        ablation[group] = evaluate(rows, models, base)[0]
    return (
        dict(
            results=results,
            selection_counts=dict(Counter(v["status"] for v in results.values())),
            ablation=ablation,
            choice=name(chosen[1]) if chosen else None,
            counts=[len(train), len(cal), len(rows)],
        ),
        chosen,
    )


def validation(data, chosen):
    _, variant, models = chosen
    test = split(data, TEST, END)
    overall, records = evaluate(test, models, variant)
    windows = []
    for start in range(TEST, END, 3 * DAY):
        stop = start + 3 * DAY
        future = split(test, start, stop)
        locked = evaluate(future, models, variant)[0]
        # Purge all positions spanning training, calibration and test boundaries.
        previous = split(data, START, start - 3 * DAY)
        cal = split(data, start - 3 * DAY, start)
        labels(previous + cal, [variant[0]])
        rolling, diag = fit(previous, cal, variant)
        moving = evaluate(future, rolling, variant)[0]
        windows.append(dict(start=start, end=stop, fixed=locked, expanding=moving, calibration=diag))
    passed = target(overall) and all(good(w["fixed"]) and good(w["expanding"]) for w in windows)
    return dict(overall=overall, windows=windows, historical_passed=passed, records=records)


def _owned_batch():
    import os

    file = OUT / "OKX-V4-progress.json"
    if not file.exists():
        return False
    state = json.loads(file.read_text())
    return state["pid"] == os.getpid() and state["stage"] == "screening"


def run(preview=False, *, execute=None):
    if hashlib.sha256(Path(__file__).with_name("OKX_V4_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Plan changed")
    authorized = not preview and (execute or (execute is None and _owned_batch()))
    prior = OUT / "OKX-V4-batch.json"
    if prior.exists() and not preview:
        saved = json.loads(prior.read_text())
        if saved["plan"] != PLAN or saved["preview"] or list(saved["universe"]) != list(SYMS):
            raise ValueError("Prior batch mismatch")
        return finish(saved, prior, authorized)
    symbols = UNIVERSE if preview else SYMS
    if not preview and any(jobs()):
        raise RuntimeError("Incomplete public archives")
    if authorized:
        # A multi-hour collector may have imported the validator before a
        # data-source repair. Read the same validation code the tests just ran.
        from importlib import reload
        from . import v4_marks

        reload(v4_marks)
    data, audit = generate(symbols, START, TEST, not preview)
    results, chosen = screen(data)
    if any(r["stale_with_trades"] for r in audit.values()):
        results["data_review_required"] = True
        chosen = None
    report = dict(
        plan=PLAN,
        universe=symbols,
        audit=audit,
        development=results,
        preview=preview,
        independent_blind_test=False,
        historical_passed=False,
        wallet_changed=False,
        stage="preview" if preview else "rejected_in_selection",
    )
    if chosen and not preview:
        frozen = freeze(chosen[1], chosen[2], data, PLAN, TEST)
        report["frozen_at"] = int(time.time())
        report["model_id"] = identity(frozen)
        OUT.mkdir(exist_ok=True)
        artifact = OUT / ("OKX-V4-frozen-" + report["model_id"] + ".json")
        if artifact.exists() and identity(json.loads(artifact.read_text())) != report["model_id"]:
            raise ValueError("Frozen file mismatch")
        if not artifact.exists():
            store(artifact, frozen)
        test, audit2 = generate(symbols, TEST, END)
        report["test_audit"] = audit2
        report.update(validation(data + test, chosen))
        if any(r["stale_with_trades"] for r in audit2.values()):
            report["historical_passed"] = False
            report["data_review_required"] = True
        report["stage"] = (
            "needs_fresh_blind_test" if report["historical_passed"] else "rejected_in_validation"
        )
    OUT.mkdir(exist_ok=True)
    path = OUT / ("OKX-V4-preview.json" if preview else "OKX-V4-batch.json")
    store(path, report)
    return finish(report, path, authorized)


def finish(report, path, execute):
    publish(path, report)
    if report["historical_passed"] and report["stage"] == "needs_fresh_blind_test" and execute:
        from .v4_blind import run as blind
        from .v4_pipeline import progress

        plan = blind(report)
        while plan["stage"] == "needs_fresh_blind_test":
            progress("waiting_blind", **{k: v for k, v in plan.items() if k != "stage"})
            time.sleep(max(1, plan["check_after"] - time.time()))
            progress("blind_replay")
            plan = blind(report)
        report.update(
            stage=plan["stage"],
            blind_metrics=plan["metrics"],
            independent_blind_test=True,
            wallet_changed=plan["stage"] == "paper_started",
        )
        store(path, report)
        publish(path, report)
    results = report["development"]
    print(path, report["stage"], results["selection_counts"], results["choice"], flush=True)
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    run(parser.parse_args().preview, execute=False)
