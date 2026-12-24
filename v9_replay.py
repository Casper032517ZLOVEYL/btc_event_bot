"""Paired full-portfolio attribution and V8-equivalent pre-ML screens."""

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from .v4_batch import DAY, END, OUT, SYMS, generate, store
from .v32_data import BATCHES, ROOT, read
from .v4_replay import simulate
from .v6_raw import replay
from . import v8_gate as gate, v8_policy as base, v8_study as v8, v9_policy as p

FIRST = gate.FIRST
CAL = FIRST + 27 * DAY
SELECT = CAL + 6 * DAY


def clock(minutes):
    warm = max(43200, 144 * minutes * 60)
    bars = {}
    for sym in SYMS:
        series = [
            r
            for t, n in reversed(BATCHES)
            if t > FIRST - warm
            for r in read(ROOT / f"bars-{t}-{n}", sym)
            if FIRST - warm <= r[0] < END
        ]
        if len(series) != (END - FIRST + warm) // 300 or series[0][0] != FIRST - warm:
            raise ValueError("Incomplete prehistory " + sym)
        bars[sym] = series
    c = p.Clock(minutes, bars)
    if any(p.closed(x, FIRST, c.span) is None for x in c.bars.values()):
        raise ValueError("Need full warmup")
    return c


def partition(rows, a, b, hold):
    return [e for e in rows if a <= e.s.at and min(e.s.at + hold * 60, e.calendar - 60) < b]


def evaluate(rows, execution, hold, model=None, triple=True):
    scored = []
    for e in rows:
        if model:
            f = base.forecast(model, e.s)
            if not f or not f["allowed"]:
                continue
            scored.append((f["expected"], e))
        else:
            scored.append((0.0, e))
    mode = f"hold{hold}"
    m, ts = replay(scored, (execution, mode))
    if triple:
        stress, _ = simulate(scored, execution, mode, 3, engine=base)
        m.update(triple_net=stress["net"], triple_flags=stress["flags"], triple_trades=stress["trades"])
    m["exits"] = dict(Counter(t["reason"] for t in ts))
    m["cost"] = m["gross"] - m["net"]
    m["minutes"] = sum(t["closed"] - t["at"] for t in ts) / (60 * len(ts)) if ts else None
    return m, ts


def raw_screen(rows, execution, hold):
    groups = defaultdict(list)
    for e in partition(rows, FIRST, CAL, hold):
        groups[base.group(e.s), int(e.s.features[0])].append(e)
    raw, pools = {}, {}
    for g in base.GROUPS:
        for style in range(len(base.STYLES)):
            w = []
            for a in range(FIRST, CAL, 9 * DAY):
                b = a + 9 * DAY
                m, _ = evaluate(partition(groups[g, style], a, b, hold), execution, hold)
                w.append(dict(m, start=a, end=b))
            issues = gate.raw_issues(w)
            raw[f"{g}-{style}"] = dict(windows=w, issues=issues)
            if not issues:
                pools.setdefault(g, []).append(style)
    return raw, pools


def verify_baseline(raw, old):
    if set(raw) != set(old):
        raise ValueError("Baseline groups differ")
    for g in old:
        for w, r in zip(raw[g]["windows"], old[g]["windows"], strict=True):
            for k, v in r.items():
                if w[k] != v:
                    raise ValueError(f"Baseline mismatch: {g}, {k}")


def run(minutes):
    if hashlib.sha256(Path(__file__).with_name("OKX_V9_PLAN.md").read_bytes()).hexdigest() != p.PLAN:
        raise ValueError("Changed study plan")
    old = json.loads((OUT / "OKX-V8-batch.json").read_text())
    c = clock(minutes)
    rows, audit = generate(SYMS, FIRST, END, policy=c, mark_loader=v8.marks)
    if not gate.complete(audit, 42):
        raise ValueError("Incomplete clock coverage")
    result = dict(plan=p.PLAN, minutes=minutes, first=FIRST, end=END, audit=audit, runs={})
    for hold in p.HOLDS[minutes]:
        usable = partition(rows, FIRST, END, hold)
        for execution in base.EXECUTIONS:
            raw, pools = raw_screen(rows, execution, hold)
            if minutes == 5:
                verify_baseline(raw, old["results"][execution]["raw"])
            item = dict(hold=hold, execution=execution, raw=raw, pools=pools)
            if pools:
                from .v9_train import selection

                item["selection"] = selection(rows, execution, hold, pools)
            item["metrics"], item["records"] = evaluate(usable, execution, hold)
            result["runs"][f"{execution}-{hold}"] = item
            print(minutes, hold, execution, len(usable), item["metrics"]["net"], pools, flush=True)
    store(OUT / f"OKX-V9-{minutes}m.json", result)


if __name__ == "__main__":
    import sys

    run(int(sys.argv[1]))
