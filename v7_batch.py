"""V7. Single locked study, with a non-promotable partial-data diagnostic mode."""

from collections import Counter
import fcntl
import hashlib
import json
from pathlib import Path
import time
from . import v7_policy as policy, v7_long, v7_gate as gate
from .v7_models import fit
from .v7_screen import screen, labels, control, evaluate, split
from .v7_history import common_first, FIRST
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
    store,
    identity,
    jobs,
    target,
    good,
)

REPORT = OUT / "OKX-V7-batch.json"


def development(data, prior):
    parts = [split(data, start, end) for start, end in ((START, CAL), (CAL, SELECT), (SELECT, TEST))]
    train, cal, rows = parts
    candidates = []
    groups = {}
    results = {}
    for mode in policy.MODES:
        for execution in policy.EXECUTIONS:
            key = (execution, mode)
            raw, pools = screen(train, key, prior)
            diagnostic = not any(pools.values())
            group = dict(raw=raw, pools=pools, diagnostic=diagnostic)
            groups["-".join(key)] = group
            allowed = (
                pools if not diagnostic else {a: list(range(len(policy.STYLES))) for a in policy.ASSETS}
            )
            print("screen", key, pools, "diagnostic", diagnostic, flush=True)
            labels([e for e in train + cal if policy.accepted(e.s, allowed)], key)
            for state in policy.STATES:
                ref = control(rows, key, allowed, state)
                for family in policy.FAMILIES:
                    name = "-".join((*key, state, family))
                    model, diag = fit(train, cal, key, allowed, state, family)
                    metrics, records = evaluate(rows, model, ref)
                    if diagnostic:
                        status = "仅诊断"
                    elif not model["models"]:
                        status = "校准失败"
                    elif not metrics["scored"]:
                        status = "无正期望且有利空间充足的信号"
                    elif not metrics["trades"]:
                        status = "无成交"
                    elif not gate.usable(metrics):
                        status = "收益或风控未通过"
                    elif not gate.beats(metrics):
                        status = "未优于基准"
                    else:
                        status = "可比较"
                        candidates.append((metrics["stress_net"], name, model))
                    results[name] = dict(
                        calibration=diag, selection=metrics, records=records, status=status
                    )
                    print(
                        name,
                        status,
                        metrics["trades"],
                        round(metrics["net"], 3),
                        round(metrics["stress_net"], 3),
                        flush=True,
                    )
    best = max(candidates, key=lambda item: item[0]) if candidates else None
    return (
        dict(
            counts=[len(r) for r in parts],
            groups=groups,
            results=results,
            choice=best[1] if best else None,
            selection_counts=dict(Counter(r["status"] for r in results.values())),
        ),
        best,
    )


def validate(data, model):
    test = split(data, TEST, END)
    overall, records = evaluate(test, model)
    windows = []
    key = model["execution"], model["mode"]
    for start in range(TEST, END, 3 * DAY):
        stop = start + 3 * DAY
        future = split(test, start, stop)
        fixed = evaluate(future, model)[0]
        train = split(data, START, start - 3 * DAY)
        cal = split(data, start - 3 * DAY, start)
        labels([e for e in train + cal if policy.accepted(e.s, model["pools"])], key)
        rolling, diag = fit(train, cal, key, model["pools"], model["state"], model["family"])
        expanding = evaluate(future, rolling)[0]
        windows.append(dict(start=start, end=stop, fixed=fixed, expanding=expanding, calibration=diag))
    passed = (
        target(overall)
        and gate.beats(overall)
        and all(good(w[k]) and gate.beats(w[k]) for w in windows for k in ("fixed", "expanding"))
    )
    return dict(overall=overall, records=records, windows=windows, historical_passed=passed)


def research(first):
    if set(SYMS) != set(policy.TIERS) or any(jobs()):
        raise RuntimeError("Missing archives")
    long = v7_long.run(first)
    if first == FIRST and not gate.verify_history(long):
        raise ValueError("Invalid history")
    data, audit = generate(SYMS, START, TEST, policy=policy)
    if any(r["stale_with_trades"] for r in audit.values()):
        raise ValueError("Stale book during trades")
    dev, best = development(data, long["rows"])
    report = dict(
        version=7,
        plan=policy.PLAN,
        tier_id=policy.TIER_ID,
        universe=SYMS,
        long=long,
        audit=audit,
        development=dev,
        preview=first != FIRST,
        stage="incomplete_history" if first != FIRST else "rejected_in_selection",
        historical_passed=False,
        independent_blind_test=False,
        wallet_changed=False,
    )
    if report["preview"] or not best:
        return report
    _, choice, model = best
    if not gate.valid_selection(report, model, choice):
        raise ValueError("Invalid selection")
    report.update(model_id=identity(model), frozen_at=int(time.time()))
    path = OUT / ("OKX-V7-frozen-" + report["model_id"] + ".json")
    if path.exists():
        raise FileExistsError("Holdout already unlocked")
    store(path, model)
    frozen = json.loads(path.read_text())
    if identity(frozen) != report["model_id"]:
        raise ValueError("Frozen model mismatch")
    test, audit = generate(SYMS, TEST, END, policy=policy)
    report["test_audit"] = audit
    report.update(validate(data + test, frozen))
    if any(r["stale_with_trades"] for r in audit.values()):
        report["historical_passed"] = False
    report["stage"] = "needs_fresh_blind_test" if report["historical_passed"] else "rejected_in_validation"
    return report


def run(execute=False):
    if hashlib.sha256(Path(__file__).with_name("OKX_V7_PLAN.md").read_bytes()).hexdigest() != policy.PLAN:
        raise ValueError("Changed V7 plan")
    OUT.mkdir(exist_ok=True)
    with (OUT / ".okx-v7.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        first = common_first()
        path = REPORT if first == FIRST else OUT / f"OKX-V7-preview-{first}.json"
        if path.exists():
            report = json.loads(path.read_text())
            if (
                report["version"] != 7
                or report["plan"] != policy.PLAN
                or report["tier_id"] != policy.TIER_ID
                or report["universe"] != list(SYMS)
                or report["preview"] != (first != FIRST)
            ):
                raise ValueError("Batch mismatch")
        else:
            report = research(first)
            store(path, report)
        from .v7_report import publish

        publish(path, report)
        if (
            execute
            and first == FIRST
            and report["historical_passed"]
            and report["stage"] == "needs_fresh_blind_test"
        ):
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
            store(path, report)
            publish(path, report)
        print(path, report["stage"], flush=True)
        return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--execute", action="store_true", help="Continue through guarded paper-only validation"
    )
    run(parser.parse_args().execute)
