"""Explain rejected signals without opening the test set or changing model selection."""

import json
import numpy as np
from .v4_policy import risk_terms, sizing
from .v4_replay import order
from .swap_paper import CAPITAL, TIERS, FEE, SLIP
from .v5_batch import (
    REPORT,
    PLAN,
    START,
    CAL,
    SELECT,
    TEST,
    SYMS,
    OUT,
    EXECUTIONS,
    MODE,
    policy,
    split,
    generate,
    route,
    labels,
    fit,
    matrix,
    vector,
    replay,
    store,
    name,
)


def capacity(rows, execution):
    audit = {}
    for symbol in SYMS:
        leverage, maintenance = TIERS.get(symbol, (5, 0.03))
        floor = 0.0012 * 1.4
        min_cost = floor / (1 + 0.25 * floor) + 2 * FEE + SLIP
        space = 1 / leverage - maintenance
        audit[symbol] = dict(
            min_risk_bps=min_cost * 10000,
            headroom_bps=space * 10000,
            impossible=min_cost >= space,
            candidates=0,
            unfilled=0,
            distance_reject=0,
            depth_or_lot=0,
            feasible=0,
        )
    for e in rows:
        row = audit[e.s.symbol]
        row["candidates"] += 1
        fill = order(e, execution, 1)
        if not fill:
            row["unfilled"] += 1
            continue
        _, px, depth = fill
        if risk_terms(e.s, px, e.spec["tickSz"]) is None:
            row["distance_reject"] += 1
        elif sizing(e.s, px, e.spec, depth, CAPITAL, CAPITAL, 0) is None:
            row["depth_or_lot"] += 1
        else:
            row["feasible"] += 1
    return audit


def run():
    study = json.loads(REPORT.read_text())
    if study["plan"] != PLAN or study["stage"] != "rejected_in_selection":
        raise ValueError("Expected completed rejected V5 study")
    d = study["development"]
    data, _ = generate(SYMS, START, TEST, policy=policy)
    result = {}
    for execution in EXECUTIONS:
        key = (execution, MODE)
        pools = d["pools"][execution]
        source = route(data, pools)
        train, cal, rows = [split(source, a, b) for a, b in ((START, CAL), (CAL, SELECT), (SELECT, TEST))]
        labels(train + cal, [key])
        by_style = {}
        for asset, styles in pools.items():
            for style in styles:
                signals = [(0.0, e) for e in rows if e.asset == asset and e.s.features[0] == style]
                by_style[asset + "-" + str(style)] = replay(signals, execution, stress=False)[0]
        check = {}
        for family in ("linear", "tree"):
            variant = (key, "rule", family)
            models, _ = fit(train, cal, variant)
            scored = []
            for asset, model in models.items():
                items = [e for e in rows if e.asset == asset]
                if not items:
                    continue
                ev = vector(model, matrix(items, model["fields"]))[0]
                adjusted = ev * model["slope"] + model["offset"]
                diag = d["results"][name(variant)]["diagnostics"][asset]
                if not (
                    np.isclose(max(adjusted), diag["max_adjusted"]) and diag["positive"] == sum(ev > 0)
                ):
                    raise ValueError("Mismatch with frozen selection")
                scored.extend((float(value), item) for value, item in zip(ev, items) if value > 0)
            metrics, records = replay(scored, execution)
            check[family] = dict(metrics=metrics, records=records)
        result[execution] = dict(
            before_return_calibration=check,
            by_style=by_style,
            capacity=capacity(split(data, START, CAL), execution),
        )
    store(OUT / "OKX-V5-diagnostics.json", result)
    from .v5_report import explain

    explain(OUT / "OKX-V5-diagnostics.json", result)
    print("Done", flush=True)


if __name__ == "__main__":
    run()
