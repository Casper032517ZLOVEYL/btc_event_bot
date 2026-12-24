"""Single pre-registered development run. Never writes an order or an active paper ledger."""

from collections import Counter
from pathlib import Path
import fcntl
import hashlib
import json
import time
from . import v6_policy as policy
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
    fit,
    usable,
    good,
    target,
    name,
    freeze,
    identity,
    store,
    jobs,
)
from .v4_models import score_events
from .v5_batch import diagnostics, FAMILIES, route
from .v6_raw import EXECUTIONS, capacity, labels, replay, screen, split

REPORT = OUT / "OKX-V6-batch.json"


def evaluate(rows, models, variant):
    key, state, family = variant
    return replay(score_events(models, rows, state, family == "meta"), key)


def development(data):
    parts = [split(data, start, end) for start, end in ((START, CAL), (CAL, SELECT), (SELECT, TEST))]
    cap = capacity(parts[0])
    print("sizing", cap["BTC"], cap["ETH"], flush=True)
    results = {}
    groups = {}
    candidates = []
    for minutes in policy.MINUTES:
        for execution in EXECUTIONS:
            key = execution, f"hold{minutes}"
            raw, pools = screen(parts[0], key)
            train, cal, rows = (route(segment, pools) for segment in parts)
            labels(train + cal, key)
            control, _ = replay([(0.0, e) for e in rows], key)
            groups["-".join(key)] = dict(
                raw=raw, pools=pools, control=control, counts=[len(train), len(cal), len(rows)]
            )
            for family in FAMILIES:
                variant = key, "rule", family
                if family != "meta":
                    models, diag = fit(train, cal, variant)
                metrics, records = evaluate(rows, models, variant)
                detail = diagnostics(rows, models)
                status = (
                    "校准未通过"
                    if not models
                    else (
                        "无正期望信号"
                        if not any(x["positive_both"] for x in detail.values())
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
                    calibration=diag, diagnostics=detail, status=status, selection=metrics, records=records
                )
                print(
                    name(variant),
                    status,
                    metrics["trades"],
                    metrics["net"],
                    metrics["stress_net"],
                    flush=True,
                )
                if usable(metrics):
                    candidates.append((metrics["stress_net"], variant, models, pools))
    chosen = max(candidates, key=lambda v: v[0]) if candidates else None
    return (
        dict(
            capacity=cap,
            counts=[len(rows) for rows in parts],
            groups=groups,
            results=results,
            choice=name(chosen[1]) if chosen else None,
            selection_counts=dict(Counter(r["status"] for r in results.values())),
        ),
        chosen,
    )


def validate(data, chosen):
    _, variant, models, _ = chosen
    test = split(data, TEST, END)
    overall, records = evaluate(test, models, variant)
    windows = []
    for start in range(TEST, END, 3 * DAY):
        end = start + 3 * DAY
        future = split(test, start, end)
        fixed = evaluate(future, models, variant)[0]
        train = split(data, START, start - 3 * DAY)
        cal = split(data, start - 3 * DAY, start)
        labels(train + cal, variant[0])
        rolling, diag = fit(train, cal, variant)
        expanding = evaluate(future, rolling, variant)[0]
        windows.append(dict(start=start, end=end, fixed=fixed, expanding=expanding, calibration=diag))
    passed = target(overall) and all(good(w[k]) for w in windows for k in ("fixed", "expanding"))
    return dict(overall=overall, records=records, windows=windows, historical_passed=passed)


def research():
    if set(SYMS) != set(policy.TIERS) or any(jobs()):
        raise RuntimeError("Missing tiers or historical archives")
    data, audit = generate(SYMS, START, TEST, policy=policy)
    if any(r["stale_with_trades"] for r in audit.values()):
        raise ValueError("Stale books with trades")
    dev, chosen = development(data)
    report = dict(
        plan=policy.PLAN,
        version=6,
        universe=SYMS,
        tier_id=policy.TIER_ID,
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
    _, variant, models, pools = chosen
    eligible = route(data, pools)
    model = freeze(variant, models, eligible, policy.PLAN, TEST)
    model.update(version=6, pools=pools, tier_id=policy.TIER_ID)
    report.update(model_id=identity(model), frozen_at=int(time.time()))
    path = OUT / ("OKX-V6-frozen-" + report["model_id"] + ".json")
    if path.exists():
        raise FileExistsError("Holdout already unlocked")
    store(path, model)
    test, audit = generate(SYMS, TEST, END, policy=policy)
    report["test_audit"] = audit
    report.update(validate(eligible + route(test, pools), chosen))
    if any(r["stale_with_trades"] for r in audit.values()):
        report["historical_passed"] = False
    report["stage"] = "needs_fresh_blind_test" if report["historical_passed"] else "rejected_in_validation"
    return report


def run(*, execute=False):
    from .v6_report import publish

    if hashlib.sha256(Path(__file__).with_name("OKX_V6_PLAN.md").read_bytes()).hexdigest() != policy.PLAN:
        raise ValueError("Plan has changed")
    OUT.mkdir(exist_ok=True)
    with (OUT / ".okx-v6.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if REPORT.exists():
            report = json.loads(REPORT.read_text())
            if (
                report["version"] != 6
                or report["plan"] != policy.PLAN
                or report["tier_id"] != policy.TIER_ID
                or report["universe"] != list(SYMS)
            ):
                raise ValueError("Batch identity mismatch")
        else:
            report = research()
            store(REPORT, report)
        publish(REPORT, report)
        if execute and report["historical_passed"] and report["stage"] == "needs_fresh_blind_test":
            from .v4_blind import run as blind

            outcome = blind(report)
            while outcome["stage"] == "needs_fresh_blind_test":
                print(outcome, flush=True)
                time.sleep(max(1, outcome["check_after"] - time.time()))
                outcome = blind(report)
            report.update(
                stage=outcome["stage"],
                blind_metrics=outcome["metrics"],
                independent_blind_test=True,
                wallet_changed=outcome["stage"] == "paper_started",
            )
            store(REPORT, report)
            publish(REPORT, report)
        print(REPORT, report["stage"], flush=True)
        return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true", help="Run gated prospective paper validation")
    run(execute=parser.parse_args().execute)
