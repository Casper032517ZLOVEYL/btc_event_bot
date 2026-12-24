"""Replay V11 and the pre-registered candidate, keeping holdout isolated."""

import json, sys, time, hashlib
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
import numpy as np
from . import v14_cache as cache, v14_policy as policy, v8_gate
from .v14_data import START, END, OUT, DAY, PLAN, verify
from .v5_raw import Costs, total
from .v4_replay import simulate, order
from .v9_replay import partition
from .v13_replay import PERIODS, summarize

DEV = OUT / "OKX-V14-development.json"
TEST = OUT / "OKX-V14-holdout.json"
LOCK = OUT / "OKX-V14-frozen.json"


def identity():
    verify()
    return dict(
        plan=PLAN,
        cache=cache.signature(),
        policy=cache.digest(Path(policy.__file__)),
        replay=cache.digest(Path(__file__)),
    )


def check():
    if json.loads(LOCK.read_text()) != identity():
        raise ValueError("Frozen code or plan changed")


def write_once(path, result):
    raw = json.dumps(result, allow_nan=False)
    with path.open("x") as f:
        f.write(raw)


def one(events, a, b, case):
    rows = [e for e in partition(events, a, b, 240) if policy.include(e.s, case)]
    scored = [(0, e) for e in rows]
    engine = policy.Engine(case)
    m, ts = simulate(scored, "limit", "hold240", 1, attribution=Costs, engine=engine)
    m.update(total(ts, m), signals=len(rows), start=a, end=b)
    for mult, key in ((2, "stress"), (3, "triple")):
        other, _ = simulate(scored, "limit", "hold240", mult, engine=policy.Engine(case))
        m.update({key + "_" + k: other[k] for k in ("net", "trades", "flags")})
        m[key + "_dd"] = other["drawdown"]
    if any(m[k] for k in ("flags", "stress_flags", "triple_flags")):
        raise ValueError("Execution integrity error")
    idx = {(e.s.symbol, e.s.at): e for e in rows}
    if len(idx) != len(rows) or len(ts) != len(engine.positions):
        raise ValueError("Signal or fill mismatch")
    for t in ts:
        at = t["at"] // 3600 * 3600
        k = t["symbol"], at
        e = idx[k]
        pos = engine.positions[k]
        if not a <= at < t["at"] < t["closed"] < min(e.calendar, b):
            raise ValueError("Out of range")
        if t["at"] != order(e, "limit", 1)[0]:
            raise ValueError("Fill changed")
        # Mark excursions from the first observation after entry, ending at actual exit or minute 30.
        start = t["at"] - at
        stop = min(1800, t["closed"] - at)
        ask = e.quotes[start:stop, 2]
        if not len(ask) or not np.isfinite(ask).all():
            raise ValueError("Missing path")
        t.update(
            signal=at,
            entry=pos.entry,
            initial_r=pos.qty * e.s.distance,
            cost_r=e.s.features[policy.COST],
            best_r=max(0.0, (pos.entry - float(ask.min())) / e.s.distance),
            adverse_r=max(0.0, (float(ask.max()) - pos.entry) / e.s.distance),
        )
    return dict(metrics=m, records=ts)


def block(args):
    a, b, case = args
    events, audit, sha = cache.panel(a, b)
    result = one(events, a, b, case)
    if a == START:
        result["halves"] = [
            one(events, t, t + 14 * DAY, case)["metrics"] for t in (START, START + 14 * DAY)
        ]
        result["audit"] = audit
    result["cache"] = sha
    return result


def baseline(old, actual):
    if len(old) != len(actual):
        raise ValueError("Different record count")
    for expected, x in zip(old, actual):
        if any(x[k] != v for k, v in expected.items() if k not in ("relative", "state", "signal_time")):
            raise ValueError("V11 diverged")


def dev_issues(results):
    baseline = [p["metrics"] for p in results["v11"]]
    m = [p["metrics"] for p in results["combined"]]
    issues = v8_gate.raw_issues(m)
    if sum(x["gross"] for x in m) <= 0:
        issues.append("Gross not positive")
    if sum(x["net"] for x in m) <= sum(x["net"] for x in baseline):
        issues.append("Did not beat V11")
    if max(x["drawdown"] for x in m) > max(x["drawdown"] for x in baseline):
        issues.append("Larger drawdown")
    return issues


def run_dev():
    if DEV.exists():
        raise FileExistsError(DEV)
    if not LOCK.exists():
        write_once(LOCK, identity())
    check()
    start = time.monotonic()
    jobs = [(a, b, k) for k in policy.CASES for a, b in PERIODS]
    rows = {k: [] for k in policy.CASES}
    with ProcessPoolExecutor(6) as pool:
        for (_, _, k), res in zip(jobs, pool.map(block, jobs)):
            rows[k].append(res)
    prior = json.loads((OUT / "OKX-V13-replay.json").read_text())["panels"]
    for i, old in enumerate(prior):
        baseline(old["base"]["records"], rows["v11"][i]["records"])
        if len({ps[i]["cache"] for ps in rows.values()}) != 1:
            raise ValueError("Mixed input sets")
    check()
    write_once(
        DEV,
        dict(frozen=identity(), results=rows, issues=dev_issues(rows), seconds=time.monotonic() - start),
    )


def test_issues(results):
    base, new = results["v11"], results["combined"]
    m = new["metrics"]
    reasons = []
    if m["gross"] <= 0 or m["net"] <= 0 or m["stress_net"] <= 0:
        reasons.append("Independent gross, net or stressed result nonpositive")
    if m["net"] <= base["metrics"]["net"]:
        reasons.append("No independent improvement")
    if summarize(new["records"])["without_best_day"] <= 0:
        reasons.append("Nonpositive without best day")
    if any(x["net"] <= 0 for x in new["halves"]):
        reasons.append("Both halves must be profitable")
    if any(not v8_gate.clean(x) for o in (base, new) for x in [o["metrics"], *o["halves"]]):
        reasons.append("Independent risk check failed")
    return reasons


def run_test():
    check()
    if TEST.exists():
        raise FileExistsError(TEST)
    dev = json.loads(DEV.read_text())
    if dev["frozen"] != identity() or dev["issues"] != dev_issues(dev["results"]):
        raise ValueError("Development mismatch")
    verify()
    cases = {k: block((START, END, k)) for k in ("v11", "combined")}
    if len({p["cache"] for p in cases.values()}) != 1:
        raise ValueError("Mixed cache")
    check()
    write_once(
        TEST, dict(frozen=identity(), dev_sha=cache.digest(DEV), results=cases, issues=test_issues(cases))
    )


if __name__ == "__main__":
    {"dev": run_dev, "check": run_test}[sys.argv[1]]()
