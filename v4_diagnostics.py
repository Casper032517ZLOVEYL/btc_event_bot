"""Selection-only attribution after rejection. Never rank or approve a model."""

import json
from .v4_batch import (
    OUT,
    SYMS,
    START,
    END,
    DAY,
    CAL,
    SELECT,
    TEST,
    PLAN,
    KEYS,
    VARIANTS,
    split,
    labels,
    fit,
    name,
)
from .v4_replay import generate, simulate, days, inputs
from .v4_models import matrix, vector, permitted
from .v3_history import store


def run():
    r = json.loads((OUT / "OKX-V4-batch.json").read_text())
    if r["plan"] != PLAN or r["stage"] != "rejected_in_selection":
        raise ValueError("Requires a rejected development batch")
    # Audit aggregate input integrity only, never inspect holdout outcomes.
    bars, _ = inputs(START, END)
    coverage = {}
    for sym in SYMS:
        _, vol, valid = days(sym, START, END, bars[sym])
        coverage[sym] = dict(
            bars=len(bars[sym]) - 144,
            stale=int(sum(~valid)),
            stale_with_trades=int(((~valid) & (vol.sum(axis=1) > 0)).sum()),
        )
    data, _ = generate(SYMS, START, TEST)
    train, cal, rows = split(data, START, CAL), split(data, CAL, SELECT), split(data, SELECT, TEST)
    labels(train + cal, KEYS)
    analysis = {}
    cache = {}
    for v in VARIANTS:
        key, state, family = v
        tag = key, state, family != "linear"
        if tag not in cache:
            cache[tag] = fit(train, cal, v)
        models, diag = cache[tag]
        result = {}
        for asset, model in models.items():
            pool = [e for e in rows if e.asset == asset and permitted(e.s, state)]
            if not pool:
                continue
            ev, p, up, down, early = vector(model, matrix(pool, model["fields"]))
            adjusted = ev * model["slope"] + model["offset"]
            result[asset] = dict(
                rows=len(pool),
                max_ev=float(max(ev)),
                max_adjusted=float(max(adjusted)),
                positive=int((ev > 0).sum()),
                positive_calibrated=int(((ev > 0) & (adjusted > 0)).sum()),
            )
        analysis[name(v)] = result
    control = {}
    for execution, mode in KEYS:
        # Diagnostic unranked ordering, constant priorities, unchanged position and risk rules.
        scored = [(0, e) for e in rows]
        m, records = simulate(scored, execution, mode, 1)
        m["stress_net"] = simulate(scored, execution, mode, 2)[0]["net"]
        m["before_fee"] = m["net"] + m["fees"]
        control[execution + "-" + mode] = m
    store(OUT / "OKX-V4-attribution.json", dict(coverage=coverage, analysis=analysis, control=control))
    print(
        "raw max",
        max(i["max_ev"] for v in analysis.values() for i in v.values()),
        "cal max",
        max(i["max_adjusted"] for v in analysis.values() for i in v.values()),
    )
    print(
        "total",
        sum(i["bars"] for i in coverage.values()),
        sum(i["stale_with_trades"] for i in coverage.values()),
    )
    for k, m in control.items():
        print(
            k,
            {
                x: m[x]
                for x in (
                    "trades",
                    "net",
                    "before_fee",
                    "fees",
                    "stress_net",
                    "flags",
                    "win_rate",
                    "payoff",
                    "pf",
                    "drawdown",
                )
            },
        )


if __name__ == "__main__":
    run()
