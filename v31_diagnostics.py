"""Post hoc attribution only. Does not tune, rank deployment candidates or change wallets."""

import argparse
import json
from statistics import mean
from .v31_study import ENDS, DAY, style
from .v31_factors import signal, expected_net
from .v3_study import split, examples, bar_step
from .v3_history import ROOT, store
from .v3_policy import Position


def attribution(e, model):
    # Same exit timing as normal replay. Decompose normal execution relative to next open.
    s = e.s
    p = Position.open(s, e.entry, e.qty, e.spec, model["mode"])
    ideal = 0.0
    for bar in e.future:
        prev = p.left
        target_hit = s.side * ((bar[2] if s.side > 0 else bar[3]) - p.entry) - p.tick >= s.distance
        event = bar_step(p, bar, 1)
        if prev != p.left:
            if (
                prev == p.qty
                and p.half
                and p.mode == "split"
                and target_hit
                and (not event or event[1] != "止损")
            ):
                ideal += p.half * (s.distance + p.tick)
                prev -= p.half
            if event:
                if event[1] == "止损":
                    mid = s.side * min(s.side * bar[1], s.side * p.stop + p.tick)
                elif event[1] == "止盈":
                    mid = p.entry + s.side * (2 * s.distance + p.tick)
                else:
                    mid = bar[4]
                ideal += prev * s.side * (mid - p.entry)
        if event:
            break
    if p.left != 0:
        raise ValueError("Trade did not settle")
    ideal += e.qty * s.side * (p.entry - e.future[0][1])
    unit = e.qty * s.distance
    return dict(
        kind=style(s),
        forecast=expected_net(model, s),
        net=p.net / unit,
        fees=p.fees / unit,
        price=ideal / unit,
        execution=(ideal - p.net - p.fees) / unit,
    )


def summarize(rows):
    if not rows:
        return {"n": 0}
    return dict(
        n=len(rows),
        win=sum(r["net"] > 0 for r in rows) / len(rows),
        **{k: mean(r[k] for r in rows) for k in ("forecast", "price", "fees", "execution", "net")},
    )


def diagnose(end):
    output = ROOT / f"net-r-{end}"
    model = json.loads((output / "model.json").read_text())
    report = json.loads((output / "report.json").read_text())
    items, _ = examples(ROOT / f"bars-{end}-28", signal)
    test = split(items, end - 9 * DAY, end)
    rows = [attribution(e, model) for e in test]
    result = {"all": summarize(rows)}
    if len(rows) != report["candidates"] or abs(result["all"]["net"] - report["actual_mean_r"]) > 1e-10:
        raise ValueError("Data or model changed")
    ranked = sorted(rows, key=lambda r: -r["forecast"])
    result["top10"] = summarize(ranked[: len(rows) // 10])
    for kind in ("trend", "pullback", "reversion"):
        result[kind] = summarize([r for r in rows if r["kind"] == kind])
    store(output / "diagnostics.json", result)
    print(end, result)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", type=int, required=True, choices=ENDS)
    diagnose(ap.parse_args().end)
