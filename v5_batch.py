"""Pre-registered signal-family discovery, cost-aware ML and a locked paper-only release path."""

from collections import Counter
from pathlib import Path
import fcntl
import hashlib
import json
import time
from . import v5_policy as policy
from .v5_policy import PLAN, accepted
from .v5_raw import Costs, screen, total, MODE, EXECUTIONS
from .v4_batch import (
    START,
    CAL,
    SELECT,
    TEST,
    END,
    DAY,
    SYMS,
    OUT,
    generate,
    split,
    labels,
    name,
    fit,
    usable,
    target,
    good,
    freeze,
    identity,
    store,
    jobs,
)
from .v4_models import matrix, vector, score_events
from .v4_replay import simulate

REPORT = OUT / "OKX-V5-batch.json"
FAMILIES = ("linear", "tree", "meta")


def route(rows, pools):
    return [e for e in rows if accepted(e.s, pools)]


def replay(scored, execution, *, stress=True):
    m, records = simulate(scored, execution, MODE, 1, attribution=Costs)
    m.update(total(records, m), scored=len(scored))
    if stress:
        for k, prefix in ((2, "stress"), (3, "triple")):
            test, _ = simulate(scored, execution, MODE, k)
            for stat in ("net", "trades", "flags", "drawdown"):
                m[prefix + "_" + ("dd" if stat == "drawdown" else stat)] = test[stat]
    return m, records


def diagnostics(rows, models):
    stats = {}
    for asset, m in models.items():
        items = [e for e in rows if e.asset == asset]
        if not items:
            continue
        ev, p, up, down, early = vector(m, matrix(items, m["fields"]))
        calibrated = ev * m["slope"] + m["offset"]
        stats[asset] = dict(
            samples=len(items),
            max_ev=float(max(ev)),
            max_adjusted=float(max(calibrated)),
            positive=int(sum(ev > 0)),
            positive_both=int(sum((ev > 0) & (calibrated > 0))),
        )
    return stats


def evaluate(rows, models, variant):
    key, state, family = variant
    scored = score_events(models, rows, state, family == "meta")
    return replay(scored, key[0])


def development(data):
    training = split(data, START, CAL)
    calibration = split(data, CAL, SELECT)
    selection = split(data, SELECT, TEST)
    raw, pools = screen(training, CAL)
    candidates = []
    results = {}
    controls = {}
    for execution in EXECUTIONS:
        key = (execution, MODE)
        train, cal, rows = [route(rows, pools[execution]) for rows in (training, calibration, selection)]
        labels(train + cal, [key])
        controls[execution] = replay([(0.0, e) for e in rows], execution)[0]
        models = {}
        for family in FAMILIES:
            variant = (key, "rule", family)
            if family != "meta":
                models, diag = fit(train, cal, variant)
            metrics, records = evaluate(rows, models, variant)
            details = diagnostics(rows, models)
            reason = (
                "校准未通过"
                if not models
                else (
                    "无正期望信号"
                    if not any(r["positive_both"] for r in details.values())
                    else (
                        "早期风险拦截"
                        if not metrics["scored"]
                        else (
                            "未成交"
                            if not metrics["trades"]
                            else "收益或风控未通过" if not usable(metrics) else "可比较"
                        )
                    )
                )
            )
            results[name(variant)] = dict(
                calibration=diag,
                diagnostics=details,
                counts=[len(train), len(cal), len(rows)],
                selection=metrics,
                status=reason,
                records=records,
            )
            print(
                name(variant), reason, metrics["trades"], metrics["net"], metrics["stress_net"], flush=True
            )
            if usable(metrics):
                candidates.append((metrics["stress_net"], variant, models))
    chosen = max(candidates, key=lambda r: r[0]) if candidates else None
    return (
        dict(
            raw=raw,
            pools=pools,
            controls=controls,
            results=results,
            choice=name(chosen[1]) if chosen else None,
            counts=[len(training), len(calibration), len(selection)],
            selection_counts=dict(Counter(v["status"] for v in results.values())),
        ),
        chosen,
    )


def validate(data, chosen):
    _, variant, models = chosen
    test = split(data, TEST, END)
    overall, records = evaluate(test, models, variant)
    windows = []
    for start in range(TEST, END, 3 * DAY):
        stop = start + 3 * DAY
        future = split(test, start, stop)
        fixed = evaluate(future, models, variant)[0]
        train = split(data, START, start - 3 * DAY)
        cal = split(data, start - 3 * DAY, start)
        labels(train + cal, [variant[0]])
        rolling, diag = fit(train, cal, variant)
        expanding = evaluate(future, rolling, variant)[0]
        windows.append(dict(start=start, end=stop, fixed=fixed, expanding=expanding, calibration=diag))
    passed = target(overall) and all(good(w[k]) for w in windows for k in ("fixed", "expanding"))
    return dict(overall=overall, records=records, windows=windows, historical_passed=passed)


def research():
    if any(jobs()):
        raise RuntimeError("Incomplete historical archives")
    data, audit = generate(SYMS, START, TEST, policy=policy)
    if any(r["stale_with_trades"] for r in audit.values()):
        raise ValueError("Stale books with trades")
    dev, chosen = development(data)
    report = dict(
        plan=PLAN,
        version=5,
        universe=SYMS,
        audit=audit,
        development=dev,
        preview=False,
        independent_blind_test=False,
        historical_passed=False,
        wallet_changed=False,
        stage="rejected_in_selection",
    )
    if not chosen:
        return report
    pools = dev["pools"][chosen[1][0][0]]
    eligible = route(data, pools)
    model = freeze(chosen[1], chosen[2], eligible, PLAN, TEST)
    model.update(version=5, pools=pools)
    report.update(model_id=identity(model), frozen_at=int(time.time()))
    path = OUT / ("OKX-V5-frozen-" + report["model_id"] + ".json")
    if path.exists():
        raise FileExistsError("Holdout already unlocked for this frozen model")
    store(path, model)
    test, audit = generate(SYMS, TEST, END, policy=policy)
    report["test_audit"] = audit
    report.update(validate(eligible + route(test, pools), chosen))
    if any(r["stale_with_trades"] for r in audit.values()):
        report["historical_passed"] = False
    report["stage"] = "needs_fresh_blind_test" if report["historical_passed"] else "rejected_in_validation"
    return report


def run(*, execute=False):
    if hashlib.sha256(Path(__file__).with_name("OKX_V5_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Study plan mismatch")
    OUT.mkdir(exist_ok=True)
    with (OUT / ".okx-v5.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if REPORT.exists():
            report = json.loads(REPORT.read_text())
            if report["plan"] != PLAN or report["version"] != 5 or report["universe"] != list(SYMS):
                raise ValueError("Saved batch mismatch")
        else:
            report = research()
            store(REPORT, report)
        from .v5_report import publish

        publish(REPORT, report)
        if execute and report["historical_passed"] and report["stage"] == "needs_fresh_blind_test":
            from .v4_blind import run as blind

            plan = blind(report)
            while plan["stage"] == "needs_fresh_blind_test":
                print(plan, flush=True)
                time.sleep(max(1, plan["check_after"] - time.time()))
                plan = blind(report)
            report.update(
                stage=plan["stage"],
                blind_metrics=plan["metrics"],
                independent_blind_test=True,
                wallet_changed=plan["stage"] == "paper_started",
            )
            store(REPORT, report)
            publish(REPORT, report)
        print(REPORT, report["stage"], flush=True)
        return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--execute", action="store_true", help="Continue through gated prospective paper validation"
    )
    run(execute=parser.parse_args().execute)
