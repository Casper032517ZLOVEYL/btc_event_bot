"""Locked V11 comparison. No wallet access. Run dev once, then check once."""

from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import json, sys, time
from . import v14_replay as r, v15_events, v15_data as data, v14_report as audit
from .v15_data import START, END, DAY, OUT
from .v14_cache import digest
from .v4_policy import MAX_DD

LOCK = OUT / "OKX-V15-frozen.json"
DEV = OUT / "OKX-V15-development.json"
TEST = OUT / "OKX-V15-holdout.json"
CASES = ("v11", "fixed60", "confirmed30", "combined")
WEEKS = tuple((t, t + 7 * DAY) for t in range(START, END, 7 * DAY))
FLOW = r.policy.FEATURES.index("signed_flow")
MID = r.policy.FEATURES.index("minute_r")


def identity():
    data.verify()
    r.check()
    if END > 1766707200 or END - START != 21 * DAY:
        raise ValueError("Period overlaps earlier research or has wrong duration")
    return dict(
        plan=data.PLAN,
        base=r.identity(),
        prior=digest(r.DEV),
        modules={
            x: digest(Path(__file__).with_name(x + ".py"))
            for x in ("v15_replay", "v15_data", "v15_events", "v14_report")
        },
    )


def check():
    if json.loads(LOCK.read_text()) != identity():
        raise ValueError("Frozen replay changed")


def confirmed(s):
    r.policy.include(s, "v11")
    if not 0 <= s.features[FLOW] <= 1:
        raise ValueError("Bad short flow")
    return s.features[FLOW] >= 0.20 and s.features[MID] > 0


def compare(events, a, b):
    subset = [e for e in events if confirmed(e.s)]
    results = {}
    for k in CASES:
        rows = subset if k in ("combined", "confirmed30") else events
        case = "fixed60" if k in ("combined", "fixed60") else "v11"
        p = r.one(rows, a, b, case)
        audit.verify_panel(p, a, b)
        results[k] = p
    return results


def develop(pair):
    events, _, sha = r.cache.panel(*pair)
    rows = compare(events, *pair)
    for p in rows.values():
        p["cache"] = sha
    return rows


def verify_dev(dev):
    check()
    if dev["frozen"] != identity() or dev["issues"] != r.dev_issues(dev["results"]):
        raise ValueError("Development evidence mismatch")
    prior = json.loads(r.DEV.read_text())["results"]
    for k in CASES:
        rows = dev["results"][k]
        if len(rows) != len(r.PERIODS):
            raise ValueError("Missing panel")
        for i, (a, b) in enumerate(r.PERIODS):
            audit.verify_panel(rows[i], a, b)
            if rows[i]["cache"] != prior["v11"][i]["cache"] or (
                k in ("v11", "fixed60") and rows[i] != prior[k][i]
            ):
                raise ValueError(("Different development data or control results", k, i))


def run_dev():
    if DEV.exists() or TEST.exists():
        raise FileExistsError("Development already run")
    start = time.monotonic()
    if not LOCK.exists():
        r.write_once(LOCK, identity())
    check()
    with ProcessPoolExecutor(len(r.PERIODS)) as pool:
        panels = list(pool.map(develop, r.PERIODS))
    rows = {k: [p[k] for p in panels] for k in CASES}
    dev = dict(
        frozen=identity(), results=rows, issues=r.dev_issues(rows), seconds=time.monotonic() - start
    )
    verify_dev(dev)
    r.write_once(DEV, dev)


def test_issues(results):
    candidate = results["combined"]
    m = candidate["metrics"]
    s = r.summarize(candidate["records"])
    checks = [
        (s["gross"] > 0, "Gross result is not positive"),
        (s["net"] > 0, "Net result is not positive"),
        (m["stress_net"] > 0, "Double-cost result is not positive"),
        (s["net"] > results["v11"]["metrics"]["net"], "No improvement over V11"),
        (s["without_best_day"] > 0, "Nonpositive without best day"),
        (sum(x["net"] > 0 for x in candidate["weeks"]) >= 2, "Fewer than two profitable weeks"),
        (s["trades"] >= 300, "Fewer than 300 independent test fills"),
        ((s["rate"] or 0) >= 0.5, "Win rate below 50% or unavailable"),
        ((s["payoff"] or 0) >= 1.5, "Payoff below 1.5 or unavailable"),
        ((s["pf"] or 0) > 1.3, "PF at most 1.3 or unavailable"),
        (
            all(
                r.v8_gate.clean(x) and not x["triple_flags"] and 0 <= x["triple_dd"] < MAX_DD
                for k in CASES
                for x in [results[k]["metrics"], *results[k]["weeks"]]
            ),
            "Risk or data integrity check failed",
        ),
    ]
    return [why for ok, why in checks if not ok]


def verify_test(test):
    check()
    if (
        test["frozen"] != identity()
        or test["dev_sha"] != digest(DEV)
        or test["audit"]["manifest"] != digest(data.MANIFEST)
    ):
        raise ValueError("Different code, development results or archive")
    rows = test["results"]
    if test["issues"] != test_issues(rows):
        raise ValueError("Holdout verdict mismatch")
    for k in CASES:
        audit.verify_panel(rows[k], START, END)
        if [(m["start"], m["end"]) for m in rows[k]["weeks"]] != list(WEEKS):
            raise ValueError("Invalid weekly replay")


def run_test():
    if TEST.exists():
        raise FileExistsError(TEST)
    verify_dev(json.loads(DEV.read_text()))
    start = time.monotonic()
    entries, stats = v15_events.build()
    if any(not START <= e.s.at < END or not 11 <= e.lag <= 13 for e in entries):
        raise ValueError("Invalid confirmation time")
    rows = compare(entries, START, END)
    weekly = [compare(entries, a, b) for a, b in WEEKS]
    for k, p in rows.items():
        p["weeks"] = [x[k]["metrics"] for x in weekly]
    test = dict(
        frozen=identity(),
        dev_sha=digest(DEV),
        audit=stats,
        results=rows,
        issues=test_issues(rows),
        seconds=time.monotonic() - start,
    )
    verify_test(test)
    r.write_once(TEST, test)


if __name__ == "__main__":
    {"dev": run_dev, "check": run_test}[sys.argv[1]]()
