"""Frozen V10 paper research. No deployment or wallet access."""

from pathlib import Path
import hashlib
import json
import sys
from . import v10_policy as p, v10_direction, v9_replay as v9, v4_marks, v8_gate
from .v4_batch import DAY, END, SYMS, OUT, store, generate
from .v4_replay import simulate
from .v5_raw import Costs, total
from .v32_data import ROOT, read, LAST

EXTRA = END + 4 * DAY
FOLDER = ROOT / f"bars-{EXTRA}-10"
CHECK = END + 3 * DAY
CUTOFF = EXTRA - 28800
SECTIONS = {"dev": (v9.FIRST, END), "bridge": (END, CHECK), "check": (CHECK, CUTOFF)}
MAIN = "asym-dynamic"


def verify():
    if hashlib.sha256(Path(__file__).with_name("OKX_V10_PLAN.md").read_bytes()).hexdigest() != p.PLAN:
        raise ValueError("Study plan mismatch")


def additional_marks(sym, start, end):
    rows = v4_marks.load(sym, END, EXTRA)
    return {k: v for k, v in rows.items() if start <= k < end}


def complete(audit, start, end):
    return set(audit) == set(SYMS) and all(
        row["seconds"] == end - start
        and row["matched_bars"] * 300 == end - start
        and not row["stale_with_trades"]
        for row in audit.values()
    )


def generate_pair(section):
    start, end = SECTIONS[section]
    if section == "dev":
        baseline = v9.clock(60)
        histories = {
            s: [
                b
                for t, n in reversed(v9.BATCHES)
                if t > start - 6 * DAY
                for b in read(ROOT / f"bars-{t}-{n}", s)
                if start - 6 * DAY <= b[0] < end
            ]
            for s in SYMS
        }
        opts = dict(mark_loader=v9.v8.marks)
    else:
        if read(FOLDER, "specs") != read(ROOT / f"bars-{LAST}-28", "specs"):
            raise ValueError("Spec change")
        histories = {s: [r for r in read(FOLDER, s) if start - 6 * DAY <= r[0] < end] for s in SYMS}
        baseline = p.hourly.Clock(60, histories)
        opts = dict(mark_loader=additional_marks, fresh=FOLDER)
    if any([r[0] for r in b] != list(range(start - 6 * DAY, end, 300)) for b in histories.values()):
        raise ValueError("Incomplete warmup")
    clock = p.Clock(histories)
    baseline.partial_archive = clock.partial_archive = section != "dev"
    old, a = generate(SYMS, start, end, policy=baseline, **opts)
    rows, b = generate(SYMS, start, end, policy=clock, **opts)
    if not all(complete(audit, start, end) for audit in (a, b)):
        raise ValueError("Incomplete market data")
    return old, rows, b


def unique(rows):
    seen = set()
    for e in sorted(rows, key=lambda e: (e.s.at, e.s.symbol)):
        key = (e.s.symbol, e.s.at // 3600)
        if key not in seen:
            seen.add(key)
            yield e


def measure(data, mode, start, end):
    hold = 360 if mode == "dynamic" else int(mode[4:])
    rows = v9.partition(data, start, end, hold)
    scored = [(0.0, e) for e in rows]
    m, ts = simulate(scored, "limit", mode, 1, engine=p, attribution=Costs)
    m.update(
        total(ts, m),
        signals=len(rows),
        extended=sum(t["closed"] > t["at"] // 300 * 300 + 14400 for t in ts),
    )
    for mult, key in ((2, "stress"), (3, "triple")):
        x, _ = simulate(scored, "limit", mode, mult, engine=p)
        m.update({key + "_" + k: x[k] for k in ("net", "trades", "flags")})
        m[key + "_dd"] = x["drawdown"]
    if any(m[k] for k in ("flags", "stress_flags", "triple_flags")) or any(
        not start <= t["at"] < t["closed"] < end for t in ts
    ):
        raise ValueError("Execution integrity error " + str(m))
    return dict(metrics=m, records=ts)


def groups(rows):
    out = {}
    for g in p.base.GROUPS:
        part = [e for e in rows if p.base.group(e.s) == g]
        windows = []
        for a in range(v9.FIRST, v9.CAL, 9 * DAY):
            b = a + 9 * DAY
            m = measure(part, "dynamic", a, b)["metrics"]
            windows.append(dict(m, start=a, end=b))
        out[g] = dict(windows=windows, issues=v8_gate.raw_issues(windows))
    return out


def run(section):
    verify()
    start, end = SECTIONS[section]
    output = OUT / f"OKX-V10-{section}.json"
    if output.exists():
        raise FileExistsError(output)
    if section != "dev":
        dev = json.loads((OUT / "OKX-V10-dev.json").read_text())
        if dev["plan"] != p.PLAN or dev["end"] != END:
            raise ValueError("Development not frozen")
    old, new, audit = generate_pair(section)
    pull = [e for e in old if e.s.features[0] == 1]
    shorts = [e for e in pull if p.base.group(e.s) == "coin-short"]
    sym = list(unique(new))
    asym = list(unique(e for e in new if p.asymmetric(e.s)))
    cases = {
        "v9": (old, "hold240"),
        "pull": (pull, "hold240"),
        "short": (shorts, "hold240"),
        "sym": (sym, "hold240"),
        "asym": (asym, "hold240"),
        "asym-30": (asym, "hold30"),
        MAIN: (asym, "dynamic"),
    }
    result = dict(
        plan=p.PLAN, section=section, start=start, end=end, audit=audit, runs={}, wallet_changed=False
    )
    for tag, (data, mode) in cases.items():
        result["runs"][tag] = r = measure(data, mode, start, end)
        print(tag, r["metrics"]["trades"], r["metrics"]["net"], r["metrics"]["stress_net"], flush=True)
    if section == "dev":
        prior = json.loads((OUT / "OKX-V9-60m.json").read_text())["runs"]["limit-240"]
        if result["runs"]["v9"]["records"] != prior["records"]:
            raise ValueError("V9 did not reproduce")
        result["raw"] = groups(asym)
        result["passed_groups"] = [g for g, item in result["raw"].items() if not item["issues"]]
        result["direction"] = v10_direction.evaluate()
        print("raw", result["passed_groups"], flush=True)
    store(output, result)


if __name__ == "__main__":
    run(sys.argv[1])
