"""Descriptive follow-up on the four hourly crypto pullback shorts; never a training input."""

from .v9_replay import (
    FIRST,
    CAL,
    END,
    clock,
    evaluate,
    partition,
    base,
    generate,
    gate,
    v8,
    SYMS,
    OUT,
    store,
)


def run():
    data, audit = generate(SYMS, FIRST, END, policy=clock(60), mark_loader=v8.marks)
    if not gate.complete(audit, 42):
        raise ValueError("Incomplete archive")
    rows = [e for e in data if base.group(e.s) == "coin-short" and e.s.features[0] == 1]
    results = {}
    for hold in (30, 240):
        for ex in base.EXECUTIONS:
            metrics, records = evaluate(partition(rows, CAL, END, hold), ex, hold)
            results[f"{ex}-{hold}"] = dict(metrics=metrics, records=records)
            print(ex, hold, metrics["trades"], metrics["net"], metrics["stress_net"], metrics["flags"])
    store(OUT / "OKX-V9-posthoc.json", dict(start=CAL, end=END, results=results, diagnostic_only=True))


if __name__ == "__main__":
    run()
