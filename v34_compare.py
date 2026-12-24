"""Descriptive ablation. Never fit, select, or approve using these results."""

import numpy as np
from .v34_study import (
    inputs,
    UNIVERSE,
    END,
    DAY,
    DIR,
    split,
    signal,
    enrich,
    group,
    v34_books,
    v34_flow,
    first_update,
    Opportunity,
    evaluate,
    read,
    store,
)
from .v34_policy import book_pressure


def run():
    histories, specs = inputs()
    start = END - 9 * DAY
    groups = {"basic": [], "book": [], "flow": [], "both": []}
    for sym in UNIVERSE:
        bars = histories[sym]
        spec = specs[sym]
        days = range(start - DAY, END, DAY)
        books = np.concatenate([np.load(v34_books.path(sym, t), allow_pickle=False) for t in days])
        volume = np.concatenate(
            [np.load(v34_flow.path(sym, t), allow_pickle=False) for t in range(start - DAY, END + DAY, DAY)]
        )[28800:]
        for i in range(len(bars) - 9 * 288, len(bars) - 6):
            s = signal(sym, bars[i - 144 : i], spec["tickSz"])
            if not s:
                continue
            s = enrich(s, {k: histories[k][i - 49 : i] for k in group(sym)})
            if not s:
                continue
            j = s.at - start + DAY
            q = books[j : j + 1815]
            lag = first_update(s, q, volume[j - 19 : j + 13])
            if lag is None:
                continue
            buy, sell = volume[j - 20 : j + 10].sum(axis=0)
            flow = s.side * (buy - sell) > 0 and (buy + sell) * 10 / s.features[8] >= 0.25
            book = book_pressure(s, q[5:10])
            item = Opportunity(s, spec, q.copy(), lag, {})
            groups["basic"].append(item)
            if book:
                groups["book"].append(item)
            if flow:
                groups["flow"].append(item)
            if book and flow:
                groups["both"].append(item)
    report = {}
    for name, rows in groups.items():
        rows.sort(key=lambda e: (e.s.at, e.s.symbol))
        stats, records = evaluate(split(rows, start, END))
        stats.pop("positive")
        stats["net_before_fees"] = stats["net"] + stats["fees"]
        report[name] = stats
        print(name, stats, flush=True)
    actual = read(DIR, "report")["diagnostic"]["all"]
    if any(report["both"][k] != actual[k] for k in ("net", "trades", "wins", "stress_net", "candidates")):
        raise ValueError("Combined replay mismatch")
    store(DIR / "ablation.json", report)


if __name__ == "__main__":
    run()
