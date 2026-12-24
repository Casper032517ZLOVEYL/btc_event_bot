"""V12 gross-first screening. No broker or paper-wallet mutations."""

import csv, hashlib, json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
from . import v12_events as ev, v12_policy as policy, v8_gate
from .v12_history import OUT, PLAN, verify, DAY, TAIL, STOP, store
from .v10_replay import measure
from .v34_study import quote_ok
from .v4_replay import order
from .v11_data import FIRST, END

DEV = FIRST + 27 * DAY
SECTIONS = (
    [(t, t + 9 * DAY) for t in range(FIRST, DEV, 9 * DAY)]
    + [(t, t + 5 * DAY) for t in range(DEV, END, 5 * DAY)]
    + [(END, TAIL)]
)
ALL = policy.NAMES + (policy.CONTROL,)
LOCK = OUT / "OKX-V12-frozen.json"
SOURCE = (
    "v12_history",
    "v12_policy",
    "v12_events",
    "v12_replay",
    "v6_policy",
    "v4_policy",
    "v4_replay",
    "v10_replay",
    "v5_raw",
    "v3_policy",
    "v34_policy",
    "v9_policy",
    "v34_study",
    "v5_policy",
    "v33_policy",
    "v10_policy",
    "v8_gate",
    "v9_replay",
    "v11_data",
    "v8_policy",
    "swap_paper",
)


def digest():
    return hashlib.sha256(
        b"".join(Path(__file__).with_name(n + ".py").read_bytes() for n in SOURCE)
    ).hexdigest()


def diagnostic(rows):
    # Single record per actual fill. Only this diagnostic sees the untraded 30m mark.
    changes = []
    for e, t, qty in rows:
        j = t - e.s.at
        before = e.quotes[j - 1]
        after = e.quotes[j + 1799]
        if not quote_ok(before, t) or not quote_ok(after, t + 1800):
            raise ValueError("Invalid markout")
        delta = e.s.side * float(after[1] + after[2] - before[1] - before[2]) / 2
        changes.append(delta * qty)
    return sum(changes)


def run_case(events, a, b):
    sample = [e for e in events if a <= e.s.at and min(e.s.at + 14400, e.calendar - 60) < b]
    if any(len(e.quotes) < 1845 for e in sample):
        raise ValueError("Insufficient horizon")
    lookup = {}
    for e in sample:
        fill = order(e, "limit", 1)
        if fill:
            lookup[e.s.symbol, fill[0]] = e
    r = measure(sample, "hold240", a, b)
    m = r["metrics"]
    m.update(
        start=a,
        end=b,
        mark30=diagnostic([(lookup[x["symbol"], x["at"]], x["at"], x["qty"]) for x in r["records"]]),
    )
    return r


def gross_ok(w):
    gross = [x["gross"] for x in w]
    return bool(
        len(w) >= 3 and sum(gross) > 0 and sum(v > 0 for v in gross) >= 2 and sum(gross) - max(gross) > 0
    )


def net_ok(w):
    # A longer expanding training span is tested against the same absolute minima.
    if len(w) == 3:
        return not v8_gate.raw_issues(w)
    v = [x["net"] for x in w]
    return (
        len(w) > 3
        and all(v8_gate.clean(x) for x in w)
        and sum(x["trades"] for x in w) >= 60
        and sum(x["clusters"] for x in w) >= 40
        and sum(x > 0 for x in v) >= 2
        and sum(v) - max(v) > 0
        and sum(x["stress_net"] for x in w) > 0
    )


def choose(history, strict):
    eligible = [k for k in policy.NAMES if gross_ok(history[k]) and (not strict or net_ok(history[k]))]
    return min(
        eligible,
        key=lambda k: (-sum(x["stress_net"] for x in history[k]), -sum(x["net"] for x in history[k]), k),
        default=None,
    )


def daily_test(records):
    # One-sided paired sign randomization on days, not independent fills.
    days = defaultdict(float)
    for x in records:
        days[x["at"] // DAY] += x["gross"]
    values = np.array([days[k] for k in sorted(days)])
    if not len(values):
        return 1.0
    rng = np.random.default_rng(20261222)
    signs = 2 * rng.integers(0, 2, (20000, len(values))) - 1
    return (1 + int(np.count_nonzero((signs @ values) >= values.sum() - 1e-10))) / 20001


def development():
    verify()
    if LOCK.exists():
        raise FileExistsError("Frozen candidate already exists")
    source = digest()
    queues, audit = ev.generate(False, ALL)
    results = {}
    for k in ALL:
        spans = [run_case(queues[k], a, b) for a, b in SECTIONS[:3]]
        w = [v["metrics"] for v in spans]
        ts = [x for v in spans for x in v["records"]]
        p = daily_test(ts)
        results[k] = dict(
            windows=w,
            gross_pass=gross_ok(w),
            issues=v8_gate.raw_issues(w),
            p=p,
            adjusted=min(1.0, 6 * p) if k != policy.CONTROL else None,
            records=ts,
        )
        print(k, len(ts), sum(m["gross"] for m in w), sum(m["net"] for m in w), flush=True)
    history = {k: v["windows"] for k, v in results.items()}
    chosen = choose(history, False) or "relay-short"
    if source != digest():
        raise ValueError("Research code changed")
    lock = dict(
        plan=PLAN,
        source=source,
        chosen=chosen,
        qualified=results[chosen]["gross_pass"] and not results[chosen]["issues"],
        audit=audit,
        results=results,
    )
    with LOCK.open("x") as f:
        json.dump(lock, f, allow_nan=False)
    print("frozen", chosen, lock["qualified"], flush=True)
    walk = []
    fixed = []
    for a, b in SECTIONS[3:]:
        rolling = choose({k: w[-3:] for k, w in history.items()}, True)
        expanding = choose(history, True)
        segment = {k: run_case(queues[k], a, b) for k in ALL}
        fixed.append(segment[chosen])
        walk.append(
            dict(
                start=a,
                end=b,
                rolling=rolling,
                expanding=expanding,
                stats={k: r["metrics"] for k, r in segment.items()},
            )
        )
        for k in ALL:
            history[k].append(segment[k]["metrics"])
    baseline = run_case(queues[policy.CONTROL], FIRST, END)
    original = json.loads((OUT / "OKX-V11-replay.json").read_text())["reference"]
    if any(v != baseline["metrics"][k] for k, v in original.items()):
        raise ValueError("V11 equivalence")
    store(
        OUT / "OKX-V12-walk.json",
        dict(
            plan=PLAN, source=source, chosen=chosen, walk=walk, fixed=fixed, baseline=baseline["metrics"]
        ),
    )


def independent():
    verify()
    lock = json.loads(LOCK.read_text())
    walk = json.loads((OUT / "OKX-V12-walk.json").read_text())
    dest = OUT / "OKX-V12-independent.json"
    if dest.exists():
        raise FileExistsError("Independent check already recorded")
    if any(
        x["source"] != digest() or x["plan"] != PLAN or x["chosen"] != lock["chosen"]
        for x in (lock, walk)
    ):
        raise ValueError("Freeze mismatch")
    key = lock["chosen"]
    early = ev.independent_direction(key)
    q, audit = ev.generate(True, (key, policy.CONTROL))
    result = {k: run_case(v, TAIL, STOP) for k, v in q.items()}
    if digest() != lock["source"]:
        raise ValueError("Code changed")
    with dest.open("x") as f:
        json.dump(
            dict(plan=PLAN, source=lock["source"], chosen=key, audit=audit, early=early, checks=result),
            f,
            allow_nan=False,
        )


if __name__ == "__main__":
    {"dev": development, "check": independent}[sys.argv[1]]()
